"""用户媒体库顺序与显隐（Emby User.Configuration）。

Emby 每个用户的「我的媒体」顺序存在 ``User.Configuration.OrderedViews``（媒体库 Guid 列表），
在「我的媒体」里隐藏某个库存在 ``MyMediaExcludes``（同样是 Guid 列表）；两者都通过
``POST /Users/{id}/Configuration`` 整份回写（所以这里和 policy 一样走「账号锁内 读最新 → 合并 → 回写」，
避免和面板 / 客户端同时改配置时互相覆盖）。

注意：媒体库的 Guid 取自 ``/Library/VirtualFolders`` 的 ``Guid`` 字段（不是数字 ItemId，
也不是 EnabledFolders 的库路径）；生产上用户默认的 OrderedViews 就是这一串 Guid。

本地表 ``user_lib_order`` 只做镜像/审计（哪个用户在面板里调整过、调整成什么顺序），
Emby 里的 Configuration 才是事实来源；读取时以 Emby 为准，Emby 读失败时退回本地镜像。
"""

import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.core import emby_multi as em

logger = logging.getLogger("uvicorn")

_LIB_TTL = 120.0
_LIB_CACHE = {}          # which -> (ts, [lib, ...])
_LIB_LOCK = threading.Lock()
_SCHEMA_READY = set()


class _KeyedLocks:
    """按账号键分段的可重入锁：不同账号互不阻塞，同账号严格串行。"""

    def __init__(self):
        self._guard = threading.Lock()
        self._slots = {}

    def hold(self, key):
        with self._guard:
            slot = self._slots.get(key)
            if slot is None:
                slot = [threading.RLock(), 0]
                self._slots[key] = slot
            slot[1] += 1
            lock = slot[0]
        lock.acquire()
        return lock

    def release(self, key):
        with self._guard:
            slot = self._slots.get(key)
            if not slot:
                return
            try:
                slot[0].release()
            except Exception:
                pass
            slot[1] -= 1
            if slot[1] <= 0:
                self._slots.pop(key, None)


_LOCKS = _KeyedLocks()


def _norm_which(which) -> int:
    try:
        return 2 if str(which).strip() in ("2", "emby2", "second") else 1
    except Exception:
        return 1


def _api(which):
    w = _norm_which(which)
    if w == 2 and not em.emby2_configured():
        raise RuntimeError("追新 Emby 未配置")
    return em.adapter_of(w)


# ==========================================
# 本地镜像表
# ==========================================
def _db_path() -> str:
    try:
        from app.core import database as _db
        return str(getattr(_db, "DB_PATH", "") or "")
    except Exception:
        return ""


def _open():
    path = _db_path()
    if not path or not os.path.exists(path):
        return None
    conn = sqlite3.connect(path, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=15000")
    except Exception:
        pass
    if path not in _SCHEMA_READY:
        try:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS user_lib_order (
                    which INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    lib_id TEXT NOT NULL,
                    lib_name TEXT NOT NULL DEFAULT '',
                    pos INTEGER NOT NULL DEFAULT 0,
                    hidden INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT,
                    PRIMARY KEY (which, user_id, lib_id)
                )"""
            )
            conn.commit()
            _SCHEMA_READY.add(path)
        except Exception as e:
            logger.warning(f"[媒体库顺序] 建表失败: {e}")
    return conn


def _local_rows(which, uid):
    """本地镜像：{lib_id: {"pos": int, "hidden": bool, "name": str}}；无记录返回 {}。"""
    conn = None
    try:
        conn = _open()
        if conn is None:
            return {}
        rows = conn.execute(
            "SELECT lib_id, lib_name, pos, hidden FROM user_lib_order WHERE which = ? AND user_id = ? ORDER BY pos",
            (_norm_which(which), str(uid or "")),
        ).fetchall()
        out = {}
        for r in rows:
            out[str(r["lib_id"])] = {"pos": int(r["pos"] or 0), "hidden": bool(r["hidden"]),
                                     "name": str(r["lib_name"] or "")}
        return out
    except Exception:
        return {}
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


def _mirror(which, uid, libs, ordered, hidden):
    """把本次保存的顺序/显隐写进本地镜像表（失败只记日志，不影响 Emby 已生效的结果）。"""
    conn = None
    try:
        conn = _open()
        if conn is None:
            return
        names = {l["id"]: l.get("name") or "" for l in libs}
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        hidden = set(hidden or ())
        try:
            from app.core.database import DB_WRITE_LOCK
        except Exception:
            DB_WRITE_LOCK = None
        if DB_WRITE_LOCK is not None:
            DB_WRITE_LOCK.acquire()
        try:
            conn.execute("DELETE FROM user_lib_order WHERE which = ? AND user_id = ?",
                         (_norm_which(which), str(uid or "")))
            for i, lid in enumerate(ordered or []):
                conn.execute(
                    "INSERT OR REPLACE INTO user_lib_order (which, user_id, lib_id, lib_name, pos, hidden, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (_norm_which(which), str(uid or ""), str(lid), names.get(lid, ""), i,
                     1 if lid in hidden else 0, now),
                )
            conn.commit()
        finally:
            if DB_WRITE_LOCK is not None:
                try:
                    DB_WRITE_LOCK.release()
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"[媒体库顺序] 镜像写入失败 which={which} uid={uid}: {e}")
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass


# ==========================================
# Emby 媒体库列表 / 用户配置
# ==========================================
def list_libraries(which=1, refresh=False):
    """某台 Emby 的媒体库列表：([{"id","name","type"}], err)。带 120s 缓存，过期失败退回旧值。"""
    w = _norm_which(which)
    now = time.time()
    with _LIB_LOCK:
        hit = _LIB_CACHE.get(w)
    if not refresh and hit and now - hit[0] < _LIB_TTL:
        return [dict(x) for x in hit[1]], ""
    try:
        res = _api(w).get("/Library/VirtualFolders", timeout=8)
        code = getattr(res, "status_code", None)
        if code != 200:
            if hit:
                return [dict(x) for x in hit[1]], ""
            return [], f"媒体库列表读取失败 HTTP {code}"
        raw = res.json() or []
    except Exception as e:
        if hit:
            return [dict(x) for x in hit[1]], ""
        return [], f"媒体库列表读取失败: {e}"
    libs, seen = [], set()
    for it in raw:
        if not isinstance(it, dict):
            continue
        lid = str(it.get("Guid") or "").strip()
        if not lid or lid in seen:
            continue
        seen.add(lid)
        libs.append({"id": lid, "name": str(it.get("Name") or "未命名媒体库"),
                     "type": str(it.get("CollectionType") or "")})
    with _LIB_LOCK:
        _LIB_CACHE[w] = (now, libs)
    return [dict(x) for x in libs], ""


def _raw_user(which, uid, timeout=8):
    """读取用户完整快照（含 Configuration 与 Policy）：(dict|None, err)。"""
    uid_s = str(uid or "").strip()
    if not uid_s:
        return None, "缺少用户 Id"
    try:
        res = _api(which).get(f"/Users/{uid_s}", timeout=timeout)
    except Exception as e:
        return None, f"读取用户配置失败: {e}"
    code = getattr(res, "status_code", None)
    if code != 200:
        return None, f"读取用户配置失败 HTTP {code}"
    try:
        data = res.json() or {}
    except Exception as e:
        return None, f"读取用户配置异常: {e}"
    return (data if isinstance(data, dict) else {}), ""


def _arrange(all_ids, ordered):
    """按 ordered 里的先后排；不在 ordered 里的按 all_ids 原顺序补在后面。"""
    pos = {}
    for i, v in enumerate(ordered or []):
        v = str(v or "").strip()
        if v and v not in pos:
            pos[v] = i
    known = [i for i in all_ids if i in pos]
    known.sort(key=lambda x: pos[x])
    rest = [i for i in all_ids if i not in pos]
    return known + rest


def _build_state(libs, ordered, excludes, policy, admin=False):
    all_ids = [l["id"] for l in libs]
    by_id = {l["id"]: l for l in libs}
    enable_all = True
    enabled = set()
    if isinstance(policy, dict):
        enable_all = bool(policy.get("EnableAllFolders", True))
        enabled = {str(x) for x in (policy.get("EnabledFolders") or [])}
    excludes = set(str(x) for x in (excludes or ()))
    out = []
    for lid in _arrange(all_ids, ordered):
        l = by_id.get(lid)
        if not l:
            continue
        allowed = enable_all or (lid in enabled)
        if not admin and not allowed:
            # 会员自助只看到自己有权限的库；管理员未开放的库不暴露给会员
            continue
        out.append({"id": l["id"], "name": l["name"], "type": l.get("type") or "",
                    "allowed": allowed, "hidden": lid in excludes, "pos": len(out)})
    return out


def user_state(which=1, uid="", admin=False):
    """某用户在某台 Emby 上的媒体库顺序/显隐。

    admin=False：会员自助视角，只返回该用户有权限看到的库；
    admin=True ：管理端视角，返回全部库并附 allowed 标记。
    返回 {"ok": bool, "err": str, "which": int, "libs": [...], "total": int,
          "shown": int, "custom": bool, "stale": bool}
    """
    w = _norm_which(which)
    libs, err = list_libraries(w)
    if err:
        return {"ok": False, "err": err, "which": w, "libs": [], "total": 0, "shown": 0,
                "custom": False, "stale": False}
    local = _local_rows(w, uid)
    data, err = _raw_user(w, uid)
    if data is None:
        if not local:
            return {"ok": False, "err": err, "which": w, "libs": [], "total": 0, "shown": 0,
                    "custom": False, "stale": False}
        # Emby 暂时读不到：用本地镜像先兜底（标 stale，不把它当权威）
        lib_by_id = {l["id"]: l for l in libs}
        l_ordered = [lid for lid, _ in sorted(local.items(), key=lambda kv: kv[1]["pos"])]
        l_excl = {lid for lid, v in local.items() if v.get("hidden")}
        out = []
        for lid in _arrange([l["id"] for l in libs], l_ordered):
            l = lib_by_id.get(lid)
            if not l:
                continue
            out.append({"id": l["id"], "name": l["name"], "type": l.get("type") or "",
                        "allowed": True, "hidden": lid in l_excl, "pos": len(out)})
        return {"ok": True, "err": "", "which": w, "libs": out, "total": len(out),
                "shown": sum(1 for x in out if not x["hidden"]), "custom": True, "stale": True}

    conf = data.get("Configuration") if isinstance(data.get("Configuration"), dict) else {}
    ordered = [str(x) for x in (conf.get("OrderedViews") or [])]
    excludes = [str(x) for x in (conf.get("MyMediaExcludes") or [])]
    out = _build_state(libs, ordered, excludes, data.get("Policy") or {}, admin=admin)
    return {"ok": True, "err": "", "which": w, "libs": out, "total": len(out),
            "shown": sum(1 for x in out if not x["hidden"]), "custom": bool(local), "stale": False}


def save_order(which=1, uid="", order_ids=None, hidden_ids=None, admin=False, timeout=10):
    """保存某用户在某台 Emby 上的媒体库顺序 / 显隐。

    order_ids ：期望顺序（可只给可见库；未给出的库保持当前相对顺序补在后面）
    hidden_ids：要隐藏在「我的媒体」里的库 id 列表；None 表示不改显隐
    admin=True：管理端调用，允许对全部库（不限于该用户 EnabledFolders 内的库）排序/显隐。
    返回 {"ok": bool, "err": str, "ordered": [...], "hidden": [...]}
    """
    w = _norm_which(which)
    uid_s = str(uid or "").strip()
    if not uid_s:
        return {"ok": False, "err": "缺少用户 Id"}
    libs, err = list_libraries(w)
    if err:
        return {"ok": False, "err": err}
    all_ids = [l["id"] for l in libs]
    if not all_ids:
        return {"ok": False, "err": "该 Emby 上还没有媒体库"}
    key = f"{w}:{uid_s}"
    _LOCKS.hold(key)
    try:
        data, err = _raw_user(w, uid_s, timeout=timeout)
        if data is None:
            return {"ok": False, "err": err}
        conf = data.get("Configuration")
        conf = dict(conf) if isinstance(conf, dict) else {}
        policy = data.get("Policy") if isinstance(data.get("Policy"), dict) else {}
        enable_all = bool(policy.get("EnableAllFolders", True))
        enabled = {str(x) for x in (policy.get("EnabledFolders") or [])}
        allowed = set(all_ids) if enable_all else (enabled & set(all_ids))
        cur_ordered = [str(x) for x in (conf.get("OrderedViews") or [])]
        cur_hidden = {str(x) for x in (conf.get("MyMediaExcludes") or [])}

        scope = set(all_ids) if admin else allowed
        arrange_scope = [x for x in all_ids if x in scope]
        wanted = []
        for v in (order_ids or []):
            v = str(v or "").strip()
            if v in scope and v not in wanted:
                wanted.append(v)
        for v in _arrange(arrange_scope, cur_ordered):
            if v not in wanted:
                wanted.append(v)
        # OrderedViews 写入整台所有库：权限外的库保留其相对位置补在后面，
        # 以后管理员开放该库时不会突然排到最前面/丢失位置
        final_ordered = list(wanted)
        for v in _arrange(all_ids, cur_ordered):
            if v not in final_ordered:
                final_ordered.append(v)

        if hidden_ids is None:
            new_hidden = set(cur_hidden)
        else:
            want_hidden = {str(v or "").strip() for v in hidden_ids} & scope
            # 权限外的库原样保留；权限内的按本次提交覆盖
            new_hidden = (cur_hidden - scope) | want_hidden
        new_hidden &= set(all_ids)

        conf["OrderedViews"] = final_ordered
        conf["MyMediaExcludes"] = sorted(new_hidden)
        try:
            res = _api(w).post(f"/Users/{uid_s}/Configuration", json=conf, timeout=timeout)
        except Exception as e:
            return {"ok": False, "err": f"写入失败: {e}"}
        code = getattr(res, "status_code", None)
        if code not in (200, 204):
            return {"ok": False, "err": f"写入失败 HTTP {code}"}

        _mirror(w, uid_s, libs, final_ordered, new_hidden)
        return {"ok": True, "err": "", "ordered": final_ordered, "hidden": sorted(new_hidden)}
    finally:
        try:
            _LOCKS.release(key)
        except Exception:
            pass


def apply_bulk(which=1, targets=None, order_ids=None, hidden_ids=None, timeout=10, workers=6):
    """管理端批量套用：targets=[(tag, emby_uid), ...]，返回 {"ok","failed","errors"}。"""
    pairs = [(str(t), str(u)) for t, u in (targets or []) if str(u or "").strip()]
    if not pairs:
        return {"ok": 0, "failed": 0, "errors": []}
    results = {}

    def _one(pair):
        tag, mu = pair
        try:
            res = save_order(which, mu, order_ids=order_ids, hidden_ids=hidden_ids,
                             admin=True, timeout=timeout)
        except Exception as e:
            res = {"ok": False, "err": str(e)}
        results[tag] = res

    n = max(1, min(int(workers or 1), len(pairs)))
    if n == 1:
        for p in pairs:
            _one(p)
    else:
        with ThreadPoolExecutor(max_workers=n) as ex:
            list(ex.map(_one, pairs))
    ok = sum(1 for v in results.values() if v.get("ok"))
    errors = [{"user_id": k, "err": v.get("err") or "失败"}
              for k, v in results.items() if not v.get("ok")]
    return {"ok": ok, "failed": len(errors), "errors": errors}
