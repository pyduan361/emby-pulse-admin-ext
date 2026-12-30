"""管理操作层（Admin Operations）。

把 Emby 侧的「用户 / 设备 / 播放权限」管理收敛成一组纯函数，不依赖 Telegram。
机器人命令与 REST API 都调用这一层，保证两条入口行为完全一致。

设计原则：
1. 所有写操作都基于「读全量 Policy -> 改字段 -> 整份回写」，
   Emby 的 POST /Users/{id}/Policy 是覆盖式写入，只提交局部字段会清空其余权限。
2. 任何失败都抛 OpError，由上层决定怎么提示，不静默吞掉。
3. 设备封禁走 Emby 原生 EnableAllDevices / EnabledDevices，
   新设备生成的 DeviceId 不在白名单内，天然进不来，重装 App 也绕不过。
"""

from __future__ import annotations

import datetime
import json
import logging
import random
import re
import secrets
import sqlite3
import string
import threading
import time
from typing import Any, Optional

from app.core.config import cfg, DB_PATH
from app.core.database import query_db
from app.core.media_adapter import media_api, media_api2
from app.core.password_policy import check_password, describe_rules
from app.core import policy_io as _pio

logger = logging.getLogger("uvicorn")


class OpError(Exception):
    """可预期的业务错误，消息直接面向用户展示。"""


# ==============================================================
# 基础工具
# ==============================================================

_user_cache: dict = {}
_user_cache_at: dict = {}
_USER_CACHE_TTL = 15


def _gen_password(length: int = 10) -> str:
    alphabet = string.ascii_letters + string.digits
    # 去掉容易看错的 0/O/1/l/I
    alphabet = "".join(c for c in alphabet if c not in "0O1lI")
    pw = ""
    for _ in range(50):
        pw = "".join(random.choice(alphabet) for _ in range(length))
        if check_password(pw)[0]:
            return pw
    return pw


def _guard_new_password(pw: str, username: Optional[str] = None) -> str:
    """改密/开户统一强密码校验：不通过直接抛 OpError（不写任何配置）。"""
    ok, why = check_password(pw, username)
    if not ok:
        raise OpError("密码强度不足：" + why + "。" + describe_rules().replace("\n", "；"))
    return pw


def _today() -> datetime.date:
    return datetime.date.today()


def today_str() -> str:
    """今天的 YYYY-MM-DD，供接口层复用。"""
    return _today().strftime("%Y-%m-%d")


def _norm(s: Any) -> str:
    return str(s or "").strip().lower()


def _require_media_server(which: int = 1):
    if int(which or 1) == 2:
        if not (cfg.get("emby2_host") and cfg.get("emby2_api_key")):
            raise OpError("追新 Emby 未配置（emby2_host / emby2_api_key）")
        return
    if not cfg.get("emby_host") or not cfg.get("emby_api_key"):
        raise OpError("媒体服务器未配置完整（emby_host / emby_api_key）")

def _api(which: int = 1):
    """取指定 Emby 实例的适配器（1=常规，2=追新）。"""
    return media_api2 if int(which or 1) == 2 else media_api

def _instances() -> list:
    """已配置的 Emby 实例列表，见 emby2_configured()。"""
    out = [1]
    try:
        from app.core import emby_multi as em
        if em.emby2_configured():
            out.append(2)
    except Exception:
        pass
    return out


def audit(action: str, target: str, detail: str = "", source: str = "bot"):
    """写审计日志，失败不影响主流程。"""
    try:
        query_db(
            "INSERT INTO admin_audit (action, target, detail, source, created_at) VALUES (?,?,?,?,?)",
            (action, target, detail, source, datetime.datetime.now().isoformat(timespec="seconds")),
        )
    except Exception as e:
        logger.warning(f"[管理] 审计写入失败: {e}")


# 客户端命中黑名单的拦截审计：守护线程每 15s 一轮，同一个会话会被反复扫到。
# 用会话 ID 做 5 分钟去重，避免审计表被同一条播放灌满；会话结束换新 ID 会重新记。
_BLOCK_AUDIT_TTL = 300.0
_block_audit_at: dict = {}


def audit_client_block(client: str, session: dict, reason: str, source: str = "enforcer"):
    """记录一次真实拦截（调用方必须已确认踢出成功）。"""
    sid = session.get("Id") or ""
    now = time.time()
    if sid and now - _block_audit_at.get(sid, 0.0) < _BLOCK_AUDIT_TTL:
        return False
    if sid:
        _block_audit_at[sid] = now
        if len(_block_audit_at) > 500:  # 防止长跑内存膨胀
            for k in [k for k, v in _block_audit_at.items() if now - v > _BLOCK_AUDIT_TTL]:
                _block_audit_at.pop(k, None)

    detail = json.dumps({
        "device": session.get("DeviceName", "未知设备"),
        "device_id": session.get("DeviceId", ""),
        "user": session.get("UserName", "未知用户"),
        "client": client,
        "reason": reason,
        "session_id": sid,
    }, ensure_ascii=False)
    audit("client_block", client, detail, source=source)
    return True


# ==============================================================
# 用户读取
# ==============================================================

def list_emby_users(force: bool = False, which: int = 1) -> list:
    """用户列表：复用全局 users_cache（常规），追新走自己的缓存，避免每次拉大接口。"""
    which = 2 if str(which) == "2" else 1
    now = time.time()
    cached = _user_cache.get(which)
    if not force and cached and (now - _user_cache_at.get(which, 0.0)) < 300:
        return cached
    if not force and which == 1:
        try:
            from app.core.users_cache import get_users as _get_cached_users
            data, _err = _get_cached_users()
            if data is not None:
                _user_cache[which] = data
                _user_cache_at[which] = now
                return data
        except Exception:
            pass

    _require_media_server(which)
    try:
        res = _api(which).get("/Users", timeout=10)
    except Exception as e:
        raise OpError(f"连接媒体服务器失败({_which_label(which)}): {e}")
    if res.status_code != 200:
        raise OpError(f"读取用户列表失败({_which_label(which)}) (HTTP {res.status_code})")

    _user_cache[which] = res.json() or []
    _user_cache_at[which] = now
    return _user_cache[which]


def _which_label(which) -> str:
    return "追新" if str(which) == "2" else "常规"


def resolve_user(key: str, which: int = 1) -> dict:
    """按 UserId / 精确用户名 / 唯一模糊匹配 找到用户（which 指定哪台 Emby）。"""
    key = (key or "").strip()
    if not key:
        raise OpError("请提供用户名")

    users = list_emby_users(which=which)

    for u in users:
        if u.get("Id") == key:
            return u
    for u in users:
        if _norm(u.get("Name")) == _norm(key):
            return u

    cands = [u for u in users if _norm(key) in _norm(u.get("Name"))]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        names = "、".join(u.get("Name", "?") for u in cands[:8])
        raise OpError(f"「{key}」匹配到多个用户：{names}\n请写完整用户名")
    raise OpError(f"找不到用户「{key}」" + ("" if int(which or 1) == 1 else f"（{_which_label(which)}）"))


def resolve_user_any(key: str) -> tuple:
    """跨两台 Emby 查用户：返回 (which, user)；只在常规找到就是 (1, u)，只在追新找到就是 (2, u)。

    两台同名都有时优先常规（面板主键 = 常规 Id），调用方需要两台都处理时自己再按名查。
    """
    first_err = None
    for w in _instances():
        try:
            u = resolve_user(key, which=w)
            return w, u
        except OpError as e:
            if first_err is None:
                first_err = e
    raise first_err or OpError(f"找不到用户「{key}」")


def _whom(key: str, which=None) -> tuple:
    """按（可选）实例定位用户：which=None 时跨两台自动找（常规优先）。返回 (which, user)。"""
    if which is None:
        return resolve_user_any(key)
    w = 2 if str(which) == "2" else 1
    return w, resolve_user(key, which=w)


def _canon_uid(u: dict) -> str:
    """用户在某台上的 Id → 面板规范主键（通用账号统一挂常规 Id 的权益）。"""
    uid = str((u or {}).get("Id") or "")
    try:
        from app.core import emby_multi as _em
        c = _em.canonical_uid(uid, str((u or {}).get("Name") or ""), q=query_db)
        return c or uid
    except Exception:
        return uid


def _siblings(user: dict, exclude=None) -> list:
    """同名账号在另一台 Emby 上的 (which, user) 列表（通用账号做双台同步用）。"""
    name = str((user or {}).get("Name") or "").strip()
    if not name:
        return []
    out = []
    for w in _instances():
        if exclude is not None and int(w) == int(exclude):
            continue
        try:
            u = resolve_user(name, which=w)
            if str(u.get("Name") or "").strip().lower() == name.lower():
                out.append((w, u))
        except Exception:
            continue
    return out


def get_meta(user_id: str) -> dict:
    row = query_db("SELECT * FROM users_meta WHERE user_id = ?", (user_id,), one=True)
    return dict(row) if row else {}


def _policy(user_id: str, which: int = 1) -> dict:
    p, err = _pio.fetch(which, user_id, timeout=10, api=_api)
    if p is None:
        raise OpError(f"读取用户策略失败 ({err})")
    return p


def _save_policy(user_id: str, policy: dict, which: int = 1) -> bool:
    ok, err = _pio.write(which, user_id, policy, timeout=10, api=_api)
    if not ok:
        raise OpError(f"写入用户策略失败 ({err})")
    return True


def _patch_pol(uid: str, mutate, which: int = 1, timeout: int = 10):
    """统一的「按账号加锁 → 读最新 Policy → mutate → 整份回写」通道。

    面板、守护线程、机器人、续期等所有改权限的路径都走这里，避免并发
    「读-改-写」互相覆盖（后写覆盖先写）导致权限被改回旧值。
    返回 (ok, err, policy)。
    """
    return _pio.patch(which, uid, mutate, timeout=timeout, api=_api)


def _patched(uid: str, mutate, which: int = 1, timeout: int = 10):
    ok, err, p = _patch_pol(uid, mutate, which=which, timeout=timeout)
    if not ok:
        raise OpError(f"写入用户策略失败 ({err})")
    return p


def _find_admin_user(which: int = 1) -> Optional[dict]:
    try:
        for u in list_emby_users(which=which):
            if (u.get("Policy") or {}).get("IsAdministrator"):
                return u
    except Exception:
        pass
    return None


def _pol(uid: str, which: int = 1) -> dict:
    """读策略：常规保持两参调用（兼容既有打桩），追新显式带 which。"""
    return _policy(uid) if int(which or 1) == 1 else _policy(uid, which=which)


def _spol(uid: str, policy: dict, which: int = 1) -> bool:
    return _save_policy(uid, policy) if int(which or 1) == 1 else _save_policy(uid, policy, which=which)


# ==============================================================
# 账号：新建 / 删除 / 改密 / 续期 / 启停
# ==============================================================

# 克隆策略时必须剔除的危险字段（防止新号拿到管理员权限）
_DANGEROUS = {"IsAdministrator", "IsDisabled", "LoginAttemptsBeforeLockout", "IsHidden"}


def _clone_policy(src: dict) -> dict:
    out = {k: v for k, v in (src or {}).items() if k not in _DANGEROUS}
    out["IsAdministrator"] = False
    out["IsDisabled"] = False
    out["LoginAttemptsBeforeLockout"] = -1
    return out


def create_user(
    name: str,
    days: Optional[int] = None,
    password: Optional[str] = None,
    max_concurrent: Optional[int] = None,
    template: Optional[str] = None,
    is_vip: bool = False,
    which: int = 1,
) -> dict:
    """开户。返回 AccountResult 字典，含明文密码（仅此一次）。which：1 常规 / 2 追新。"""
    which = 2 if str(which) == "2" else 1
    name = (name or "").strip()
    if not name:
        raise OpError("用户名不能为空")
    if len(name) > 32:
        raise OpError("用户名过长（上限 32 字符）")
    if re.search(r"[\s/\\\"'<>]", name):
        raise OpError("用户名不能包含空格、引号或斜杠")

    given_pw = bool((password or "").strip())
    if given_pw:
        # 管理员自填密码也必须过硬密码规则（与面板/bot 改密同一套）
        _guard_new_password(password, name)

    for u in list_emby_users(which=which):
        if _norm(u.get("Name")) == _norm(name):
            raise OpError(f"账号「{name}」已存在")

    # 跨台 + 面板查重：即使只建常规，也不能与追新 Emby 或面板已有账号重名
    from app.core import emby_multi as _em
    _taken = _em.lookup_name_exists(
        name, check_emby2=_em.emby2_configured(), q=query_db,
        skip_emby1=(which == 1),
    )
    _taken_msg = _em.name_conflict_message(_taken)
    if _taken_msg:
        raise OpError(_taken_msg.replace("用户名已被使用", f"账号「{name}」已存在"))

    # 模板先校验，避免建完号才发现模板名写错、留下没有元数据的孤儿账号
    tpl_user = resolve_user(template, which=which) if template else None

    if not given_pw:
        # 自动生成的初始密码也要过强密码规则（含「不能包含用户名」）
        for _ in range(40):
            password = _gen_password()
            if check_password(password, name)[0]:
                break

    try:
        res = _api(which).post("/Users/New", json={"Name": name}, timeout=15)
    except Exception as e:
        raise OpError(f"创建失败: {e}")
    if res.status_code != 200:
        raise OpError(f"创建失败 (HTTP {res.status_code}): {res.text[:200]}")

    _new_u = res.json() or {}
    uid = _new_u.get("Id")
    if not uid:
        raise OpError("创建失败：接口未返回用户 Id")
    try:
        from app.core import personal as _pm0
        _born = _pm0.born_str(_new_u)
    except Exception:
        _born = ""

    # 1) 密码
    _set_password(uid, password, which=which)

    # 2) 策略：优先克隆指定模板，否则克隆管理员（去危险字段）
    try:
        if template:
            src_user = resolve_user(template, which=which)
        else:
            src_user = _find_admin_user(which=which)
        if src_user:
            src_policy = src_user.get("Policy") or _pol(src_user["Id"], which)
            _spol(uid, _clone_policy(src_policy), which)
    except OpError:
        raise
    except Exception as e:
        logger.warning(f"[管理] 克隆策略失败，保留 Emby 默认策略: {e}")

    # 3) 到期 / 并发 / VIP
    expire = (_today() + datetime.timedelta(days=days)).strftime("%Y-%m-%d") if days else None
    _upsert_meta(uid, expire_date=expire, max_concurrent=max_concurrent,
                 is_vip=1 if is_vip else 0, created_at=_born or None)

    list_emby_users(force=True, which=which)
    audit("create_user", name, f"days={days} max={max_concurrent} vip={is_vip} which={which}")

    return {
        "id": uid,
        "name": name,
        "password": password,
        "expire": expire,
        "max_concurrent": max_concurrent,
        "is_vip": is_vip,
    }


def create_user_both(
    name: str,
    days: Optional[int] = None,
    password: Optional[str] = None,
    max_concurrent: Optional[int] = None,
    template: Optional[str] = None,
    is_vip: bool = False,
) -> dict:
    """在常规 + 追新同时创建同名账号（通用账号）：任一台失败回滚已建账号。"""
    from app.core import emby_multi as _em

    name = (name or "").strip()
    if not name:
        raise OpError("用户名不能为空")
    if len(name) > 32:
        raise OpError("用户名过长（上限 32 字符）")
    if re.search(r"[\s/\\\"'<>]", name):
        raise OpError("用户名不能包含空格、引号或斜杠")
    if not _em.emby2_configured():
        raise OpError("追新 Emby 未配置（emby2_host / emby2_api_key）")

    given_pw = bool((password or "").strip())
    if given_pw:
        _guard_new_password(password, name)

    for w in (1, 2):
        for u in list_emby_users(which=w):
            if _norm(u.get("Name")) == _norm(name):
                raise OpError(f"账号「{name}」已存在")

    _taken = _em.lookup_name_exists(name, check_emby2=True, q=query_db, skip_emby1=False)
    _taken_msg = _em.name_conflict_message(_taken)
    if _taken_msg:
        raise OpError(_taken_msg.replace("用户名已被使用", f"账号「{name}」已存在"))

    if not given_pw:
        for _ in range(40):
            password = _gen_password()
            if check_password(password, name)[0]:
                break

    created = []
    born_map = {}
    try:
        for w in (1, 2):
            res = _api(w).post("/Users/New", json={"Name": name}, timeout=15)
            if res.status_code != 200:
                raise OpError(f"创建失败({_which_label(w)}) (HTTP {res.status_code}): {res.text[:200]}")
            _nu = res.json() or {}
            uid = _nu.get("Id")
            if not uid:
                raise OpError(f"创建失败({_which_label(w)})：接口未返回用户 Id")
            try:
                from app.core import personal as _pm0
                born_map[w] = _pm0.born_str(_nu)
            except Exception:
                born_map[w] = ""
            created.append((w, uid))
            _set_password(uid, password, which=w)
            try:
                src_user = resolve_user(template, which=w) if template else _find_admin_user(which=w)
                if src_user:
                    src_policy = src_user.get("Policy") or _pol(src_user["Id"], w)
                    _spol(uid, _clone_policy(src_policy), w)
            except OpError:
                raise
            except Exception as e:
                logger.warning(f"[管理] 克隆策略失败({_which_label(w)}): {e}")
    except Exception:
        for w_done, uid_done in created:
            try:
                _api(w_done).delete(f"/Users/{uid_done}", timeout=10)
            except Exception:
                pass
        raise

    e1 = next(uid for w, uid in created if w == 1)
    e2 = next(uid for w, uid in created if w == 2)
    _em._save_link(name, emby1_id=e1, emby2_id=e2, primary_id=e1, q=query_db)

    expire = (_today() + datetime.timedelta(days=days)).strftime("%Y-%m-%d") if days else None
    # 到期 / VIP 账号共享（两台一致）；并发只作为各自初始值写入，之后互不同步
    _upsert_meta(e1, expire_date=expire, max_concurrent=max_concurrent,
                 is_vip=1 if is_vip else 0, created_at=born_map.get(1) or None)
    _upsert_meta(e2, expire_date=expire, max_concurrent=max_concurrent,
                 is_vip=1 if is_vip else 0, created_at=born_map.get(2) or None)
    for w in (1, 2):
        try:
            list_emby_users(force=True, which=w)
        except Exception:
            pass
    audit("create_user", name, f"days={days} max={max_concurrent} vip={is_vip} which=both")
    return {
        "id": e1,
        "id2": e2,
        "name": name,
        "password": password,
        "expire": expire,
        "max_concurrent": max_concurrent,
        "is_vip": is_vip,
    }


_SHARED_META_KEYS = ("points", "req_quota", "expire_date", "growth",
                     "sign_streak", "last_checkin_date", "is_vip", "remark")


def _upsert_meta(user_id: str, **fields):
    """写某台账号的 users_meta 行。

    共享字段（到期 / VIP / 备注 / 币 / 额度 / 成长签到）写入后会同步账号的
    规范主键行与同账号另一台已存在的行，保证两台一致；并发上限等独立字段只
    写当前这一行（不同步）。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return
    exist = query_db("SELECT 1 FROM users_meta WHERE user_id = ?", (uid,), one=True)
    if exist:
        sets, vals = [], []
        for k, v in fields.items():
            if v is not None:
                sets.append(f"{k} = ?")
                vals.append(v)
        if sets:
            vals.append(uid)
            query_db(f"UPDATE users_meta SET {', '.join(sets)} WHERE user_id = ?", tuple(vals))
    else:
        cols, vals = ["user_id", "created_at"], [uid, None]
        for k, v in fields.items():
            if k == "created_at":
                continue
            if v is not None:
                cols.append(k)
                vals.append(v)
        created = fields.get("created_at") or datetime.datetime.now().isoformat(timespec="seconds")
        vals[1] = created
        marks = ",".join("?" for _ in cols)
        query_db(f"INSERT INTO users_meta ({','.join(cols)}) VALUES ({marks})", tuple(vals))
    shared = {k: v for k, v in fields.items()
              if k in _SHARED_META_KEYS and v is not None}
    if shared:
        try:
            from app.core import personal as _pm
            canon = _pm.canonical_of(uid, q=query_db) or uid
            if canon != uid:
                query_db("INSERT OR IGNORE INTO users_meta (user_id, points, req_quota) VALUES (?, 0, -1)", (canon,))
            _pm.update_shared(canon, shared, canonical=canon, q=query_db)
        except Exception:
            pass


def _set_password(user_id: str, new_pw: str, which: int = 1) -> bool:
    """管理员重置密码。Emby 4.x 允许 API Key 调用时不校验 CurrentPw。"""
    api = _api(which)
    payloads = [
        {"Id": user_id, "NewPw": new_pw},
        {"Id": user_id, "CurrentPw": "", "NewPw": new_pw},
        {"CurrentPw": "", "NewPw": new_pw, "ResetPassword": False},
    ]
    last = None
    for body in payloads:
        try:
            res = api.post(f"/Users/{user_id}/Password", json=body, timeout=10)
            if res.status_code in (200, 204):
                return True
            last = f"HTTP {res.status_code} {res.text[:120]}"
        except Exception as e:
            last = str(e)
    raise OpError(f"密码设置失败: {last}")


def reset_password(key: str, new_pw: Optional[str] = None, which=None) -> dict:
    w, user = _whom(key, which)
    given_pw = bool((new_pw or "").strip())
    if given_pw:
        _guard_new_password(new_pw, user.get("Name") or key)
    pw = new_pw or _gen_password()
    _set_password(user["Id"], pw, which=w)
    # 通用账号两台密码要一致：另一台也一起改（失败不影响主结果，只记日志）
    if which is None:
        for ow, ou in _siblings(user, exclude=w):
            try:
                _set_password(ou["Id"], pw, which=ow)
            except Exception as e:
                logger.warning(f"[管理] 重置密码同步另一台失败: {e}")
    # 管理员重置为强密码：清掉该账号的弱密码宽限记录，不再提醒/封禁
    try:
        from app.services import weak_pw_guard as _wpg
        _wpg.clear_weak(_canon_uid(user), "admin_reset_password")
    except Exception:
        pass
    audit("reset_password", user.get("Name", key))
    return {"id": user["Id"], "name": user.get("Name"), "password": pw}


def _rows_for_account(key: str, which=None) -> list:
    """定位账号并返回要一起处理的目标实例 [(which, user)]。

    which=None 时包含该用户名在两台 Emby 上的全部账号（通用号两台一起处理，
    管理端按「账号」操作；数据仍各写各的 users_meta 行）；which 指定时只处理那台。
    """
    w, user = _whom(key, which)
    out = [(w, user)]
    if which is None:
        for sw, su in _siblings(user, exclude=w):
            out.append((sw, su))
    return out


def _ensure_meta_row(user: dict) -> None:
    """确保该台账号的 users_meta 行存在（缺行时从同账号另一台复制初始权益）。"""
    try:
        from app.core import personal as _pm
        _pm.ensure_row(str((user or {}).get("Id") or ""), canonical=_canon_uid(user or {}), q=query_db)
    except Exception:
        pass


def _account_uid(targets: list, fallback_key: str = "") -> str:
    """取账号规范主键（canonical）用于读写共享字段。"""
    uid = str((targets[0][1].get("Id") if targets else "") or fallback_key or "")
    try:
        from app.core import personal as _pm
        return _pm.canonical_of(uid, q=query_db) or uid if uid else uid
    except Exception:
        return uid


def _parse_expire(cur) -> datetime.date:
    base = _today()
    if cur:
        try:
            d = datetime.datetime.strptime(str(cur)[:10], "%Y-%m-%d").date()
            if d > base:
                base = d
        except ValueError:
            pass
    return base


def renew_user(key: str, days: int, which=None) -> dict:
    if days <= 0:
        raise OpError("续期天数必须大于 0")
    targets = _rows_for_account(key, which)
    if not targets:
        raise OpError(f"找不到用户「{key}」")
    primary_name = (targets[0][1].get("Name") if targets else "") or key
    canon = _account_uid(targets, key)
    # 先确保各目标行存在（新拆出的另一台行会复制当前共享到期）
    for w, user in targets:
        _ensure_meta_row(user)
    # 延展基准取账号共享到期（两台一致），避免各算各的
    base_w = _today()
    for probe_uid in [canon] + [str(u.get("Id") or "") for _w, u in targets]:
        if not probe_uid:
            continue
        d = _parse_expire(get_meta(probe_uid).get("expire_date"))
        if d > base_w:
            base_w = d
    new_expire = (base_w + datetime.timedelta(days=days)).strftime("%Y-%m-%d")
    # 共享到期：写 canonical 并同步同账号另一台行（两台一致）
    _upsert_meta(canon, expire_date=new_expire)
    for w, user in targets:
        uid = str(user.get("Id") or "")
        _upsert_meta(uid, expire_date=new_expire)
        # 续期后把因到期被停用的账号解停（目标台；通用号两台一起生效）
        try:
            ok, err, _p = _pio.set_disabled(w, uid, False, timeout=10, api=_api)
            if not ok:
                raise OpError(err)
        except Exception as e:
            logger.warning(f"[管理] 续期解停失败({_which_label(w)}): {e}")
    audit("renew", primary_name, f"+{days} -> {new_expire}")
    return {"name": primary_name, "expire": new_expire, "days": days}


def set_expire(key: str, date_str: str, which=None) -> dict:
    targets = _rows_for_account(key, which)
    if not targets:
        raise OpError(f"找不到用户「{key}」")
    primary_name = (targets[0][1].get("Name") if targets else "") or key
    canon = _account_uid(targets, key)
    for _w, user in targets:
        _ensure_meta_row(user)
    if _norm(date_str) in ("clear", "none", "0", "-"):
        _upsert_meta(canon, expire_date="")
        for _w, user in targets:
            _upsert_meta(str(user.get("Id") or ""), expire_date="")
        audit("set_expire", primary_name, "cleared")
        return {"name": primary_name, "expire": None}
    try:
        d = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise OpError("日期格式应为 YYYY-MM-DD")
    new_exp = d.strftime("%Y-%m-%d")
    # 到期日账号共享：两台一致
    _upsert_meta(canon, expire_date=new_exp)
    for _w, user in targets:
        user = dict(user)
        _upsert_meta(str(user.get("Id") or ""), expire_date=new_exp)
    audit("set_expire", primary_name, new_exp)
    return {"name": primary_name, "expire": new_exp}


def set_disabled(key: str, disabled: bool, which=None) -> dict:
    """启停账号。读全量策略后整份回写，避免清空其他权限；通用账号两台一起生效。"""
    w, user = _whom(key, which)
    targets = [(w, user)] + (_siblings(user, exclude=w) if which is None else [])
    for tw, tu in targets:
        ok, err, _p = _pio.set_disabled(tw, tu["Id"], bool(disabled), timeout=10, api=_api)
        if not ok:
            raise OpError(f"写入用户策略失败 ({err})")
        if disabled:
            kick_user_sessions(tu["Id"], reason="账号已被管理员停用", which=tw)

    audit("disable" if disabled else "enable", user.get("Name", key))
    return {"name": user.get("Name"), "disabled": bool(disabled)}


def set_disabled_by_id(user_id: str, disabled: bool, which: int = 1,
                       username: str = "", reason: str = "") -> bool:
    """按 uid 直接启停（调用方已确认这台上的账号 Id，不再按用户名反查）。"""
    _st = {"changed": False}

    def _m(p):
        if bool(p.get("IsDisabled")) == bool(disabled):
            return False
        p["IsDisabled"] = bool(disabled)
        if not disabled:
            p["LoginAttemptsBeforeLockout"] = -1
        _st["changed"] = True
        return None

    ok, err, _p = _patch_pol(user_id, _m, which=which)
    if not ok:
        raise OpError(f"写入用户策略失败 ({err})")
    if not _st["changed"]:
        return True
    if disabled:
        kick_user_sessions(user_id, reason=reason or "账号已被管理员停用", which=which)
    audit("disable" if disabled else "enable", username or user_id,
          f"which={which}")
    return True


def disable_weak_password(user_id: str, username: str = "", dead_at: str = "",
                          which: int = 1) -> dict:
    """弱密码宽限期满自动封禁（which：账号所在的 Emby 实例）。

    权限口径：走和手工 /ban 完全相同的写策略通道（emby_api_key 整份回写 Policy +
    踢掉在线会话 + 写审计），因此 bot 的自助封禁权限与管理员手动封禁一致。
    管理员账号不自动封禁（防止把后台管理员一起锁死）。
    读/写策略失败会抛 OpError，由调用方保留 pending 下轮重试。
    """
    policy = _pol(user_id, which)
    if policy.get("IsAdministrator"):
        audit("skip_auto_disable_weak_pw", username or user_id,
              f"dead={dead_at} reason=administrator", source="daemon")
        return {"disabled": False, "skipped": "administrator", "name": username}
    already = bool(policy.get("IsDisabled"))
    if not already:
        ok, err, _p = _pio.set_disabled(which, user_id, True, timeout=10, api=_api)
        if not ok:
            raise OpError(f"写入用户策略失败 ({err})")
        kick_user_sessions(user_id, reason="弱密码超过宽限期未修改，自动封禁", which=which)
    audit("auto_disable_weak_pw", username or user_id,
          f"dead={dead_at} already={'1' if already else '0'}", source="daemon")
    return {"disabled": True, "already": already, "name": username}


def _delete_targets(key: str, q=None):
    """解析删号目标：返回 (账号名, [(which, user)])。

    删号必须两台 Emby 一起删（需求）：优先按面板映射（emby_user_links 的
    emby1_id / emby2_id）逐台核对账号，映射缺失时再按用户名在每台精确定位。
    不依赖「上一台还查不查得到这个 uid」—— 上一次只删了一台就失败时，
    已删那台查不到 uid，重试必须靠映射 / 用户名把另一台删干净。
    """
    key = str(key or "").strip()
    if not key:
        raise OpError("请提供用户名")
    _q = q or query_db
    link = None
    try:
        from app.core import emby_multi as _em
        link = _em.link_row_by_uid(key, q=_q) or _em.link_row(key, q=_q)
    except Exception:
        link = None
    link_name = str((link or {}).get("name") or "").strip()
    ids = {1: str((link or {}).get("emby1_id") or "").strip(),
           2: str((link or {}).get("emby2_id") or "").strip()}

    targets = []
    unreachable = []
    for w in _instances():
        try:
            users = list_emby_users(force=True, which=w)
        except OpError as e:
            unreachable.append(f"{_which_label(w)}: {e}")
            continue
        found = None
        want_id = ids.get(w, "")
        if want_id:
            for u in users:
                if str(u.get("Id") or "") == want_id:
                    found = u
                    break
        if found is None and link_name:
            for u in users:
                if _norm(u.get("Name")) == _norm(link_name):
                    found = u
                    break
        if found is None:
            # 入参本身可能就是指这台上的 uid / 精确用户名
            for u in users:
                if str(u.get("Id") or "") == key:
                    found = u
                    break
                if not link_name and _norm(u.get("Name")) == _norm(key):
                    found = u
                    break
        if found is not None:
            targets.append((w, found))

    if unreachable:
        raise OpError("Emby 暂时无法连接，为避免只删一台留下孤儿账号，本次未删除："
                      + "；".join(unreachable))

    acct_name = link_name or (str(targets[0][1].get("Name") or "").strip() if targets else "") or key

    if not targets:
        # 保留旧的唯一模糊匹配（例如管理员只记得部分用户名）
        w, u = resolve_user_any(key)
        targets = [(w, u)]
        for sw, su in _siblings(u, exclude=w):
            targets.append((sw, su))
        acct_name = str(u.get("Name") or acct_name)
    return acct_name, targets


def delete_user(key: str, which=None, q=None) -> dict:
    """删除账号：两台 Emby 上的同名账号必须一起删。

    which 参数仅为兼容旧调用保留，不再按台只删一台 —— 任何入口（网页单删 /
    批量删除 / Bot 管理命令 / 退群逾期清理）都走这里，保证两台同步删除：
    - 先确认两台都连得上，任一台连不上就报错不删，避免只删一台留下孤儿账号；
    - 两台都删成功后，才清理 users_meta / 绑定 / 同名映射；
    - 某台删除失败时报错并保留映射，下次重试按映射 / 用户名就能把剩下那台删干净。
    """
    _q = q or query_db
    acct_name, targets = _delete_targets(key, q=_q)
    for _w, _u in targets:
        if (_u.get("Policy") or {}).get("IsAdministrator"):
            raise OpError("拒绝删除管理员账号")

    deleted, failed = [], []
    for tw, tu in targets:
        tuid = tu.get("Id")
        try:
            kick_user_sessions(tuid, reason="账号已被删除", which=tw)
        except Exception:
            pass
        sc = 0
        try:
            res = _api(tw).delete(f"/Users/{tuid}", timeout=10)
            sc = int(getattr(res, "status_code", 0) or 0)
        except Exception:
            sc = 0
        if sc in (200, 204, 404):
            deleted.append((tw, tu))
            try:
                list_emby_users(force=True, which=tw)
            except Exception:
                pass
        else:
            failed.append(f"{_which_label(tw)}(HTTP {sc or 'ERR'})")

    if failed:
        done_txt = "、".join(_which_label(w) for w, _ in deleted)
        raise OpError(
            "删除失败：" + "、".join(failed)
            + (f"；已删：{done_txt}，另一台待重试" if done_txt else "")
            + "。映射已保留，下次重试会继续删剩余那台")

    canon = key
    try:
        from app.core import emby_multi as _em
        canon = _em.canonical_uid(str(targets[0][1].get("Id") or ""), acct_name, q=_q) or key
    except Exception:
        canon = key
    try:
        from app.core import personal as _pm
        _pm.purge_rows(canon, extra=[t[1].get("Id") for t in targets] + [key], q=_q)
    except Exception:
        _q("DELETE FROM users_meta WHERE user_id = ?", (canon,))
    try:
        from app.core import emby_multi as _em
        _em._forget_link(acct_name, q=_q)
    except Exception:
        pass
    audit("delete_user", acct_name, "which=" + ",".join(str(w) for w, _ in targets))
    return {"name": acct_name, "deleted": [_which_label(w) for w, _ in targets]}


def set_vip(key: str, on: bool, which=None, by: str = "") -> dict:
    targets = _rows_for_account(key, which)
    if not targets:
        raise OpError(f"找不到用户「{key}」")
    primary_name = (targets[0][1].get("Name") if targets else "") or key
    canon = _account_uid(targets, key)
    for _w, user in targets:
        _ensure_meta_row(user)
    # VIP 账号共享：canonical + 同账号另一台行一致
    _upsert_meta(canon, is_vip=1 if on else 0)
    for _w, user in targets:
        _upsert_meta(str(user.get("Id") or ""), is_vip=1 if on else 0)
    _detail = str(on) + (f" by 管理员 {by}" if by else "")
    audit("set_vip", primary_name, _detail)
    return {"name": primary_name, "vip": bool(on)}


def set_concurrent(key: str, n: int, which=None) -> dict:
    """并发上限按台独立，绝不同步另一台：只改目标这一台的行。"""
    if n < 0:
        raise OpError("并发数不能为负")
    w, user = _whom(key, which)
    primary_name = user.get("Name") or key
    _ensure_meta_row(user)
    _upsert_meta(str(user.get("Id") or ""), max_concurrent=n)
    audit("set_concurrent", primary_name, f"{n} which={w}")
    return {"name": primary_name, "max_concurrent": n, "which": w}


# ==============================================================
# 会话 / 设备
# ==============================================================

def list_sessions(which: int = 1) -> list:
    _require_media_server(which)
    try:
        res = _api(which).get("/Sessions", timeout=15)
    except Exception as e:
        raise OpError(f"读取会话失败: {e}")
    if res.status_code != 200:
        raise OpError(f"读取会话失败 (HTTP {res.status_code})")
    return res.json() or []


_PLAY_CACHE = {"data": None, "at": 0.0, "refreshing": False}
_PLAY_TTL = 15.0
_PLAY_STALE = 300.0
_PLAY_LOCK = threading.Lock()


def _refresh_playing_sessions():
    """抓「正在播放」会话，两台 Emby 都扫，并给每条会话打上 _Which 标记。

    多 Emby 下这里原来只看常规 —— 追新上用被封客户端的会话永远扫不到，
    等于「加进黑名单也不踢」。_Which 同时给 kick_device 用：踢设备必须打到
    会话真正所在的那一台，否则拿着常规的 key 去踢追新的会话只会 404。
    """
    global _PLAY_CACHE
    data = []
    for which in _instances():
        try:
            res = _api(which).get("/Sessions?ActiveWithinSeconds=3600", timeout=15)
            if res.status_code != 200:
                continue
            for s in (res.json() or []):
                if not s.get("NowPlayingItem"):
                    continue
                s["_Which"] = which
                data.append(s)
        except Exception as e:
            logger.warning(f"[管理] 读取正在播放失败(实例{which}): {e}")
    with _PLAY_LOCK:
        _PLAY_CACHE["data"] = data
        _PLAY_CACHE["at"] = time.time()
        _PLAY_CACHE["refreshing"] = False


def playing_sessions() -> list:
    """正在播放会话：TTL 15s，过期后用旧值并在后台刷新（不会让按钮卡住）。"""
    now = time.time()
    cached = _PLAY_CACHE.get("data")
    if cached is not None and now - _PLAY_CACHE.get("at", 0.0) < _PLAY_TTL:
        return cached
    if cached is not None and now - _PLAY_CACHE.get("at", 0.0) < _PLAY_STALE:
        with _PLAY_LOCK:
            if _PLAY_CACHE["refreshing"]:
                return cached
            _PLAY_CACHE["refreshing"] = True
        threading.Thread(target=_refresh_playing_sessions, daemon=True, name="playing-refresh").start()
        return cached
    _refresh_playing_sessions()
    return _PLAY_CACHE.get("data") or []


def _is_web_data_session(s: dict) -> bool:
    """网页看数据会话：网页客户端且没有 NowPlayingItem。

    这是「会话范围过滤」，不是第二套客户端判定 —— 黑白名单判定仍只在
    app.core.client_rules.decide() 一处。网页看数据不封，所以这类会话不进入
    判定；网页一旦有 NowPlayingItem（网页播放）则照常判定。
    """
    if s.get("NowPlayingItem"):
        return False
    dev = (s.get("DeviceName") or "").lower()
    cli = (s.get("Client") or "").lower()
    web_dev = any(t in dev for t in ("web", "browser", "chrome", "safari", "edge", "firefox"))
    web_cli = cli in ("web", "emby web", "embyweb", "embypulse", "emby pulse")
    return bool(web_dev or web_cli)


_LOGIN_CACHE = {"data": None, "at": 0.0, "refreshing": False}
_LOGIN_TTL = 15.0
_LOGIN_STALE = 300.0
_LOGIN_LOCK = threading.Lock()


def _refresh_login_sessions():
    """抓「已登录未播放」会话，两台 Emby 都扫（同 _refresh_playing_sessions）。"""
    global _LOGIN_CACHE
    data = []
    for which in _instances():
        try:
            # 用 24h 窗口覆盖「登录后长时间挂着的黑名单客户端」——只看 1 小时会漏掉
            # 一直在线但超过 1 小时没上报活动的会话（线上实测存在这种会话）。
            res = _api(which).get("/Sessions?ActiveWithinSeconds=86400", timeout=15)
            if res.status_code != 200:
                continue
            for s in (res.json() or []):
                if _is_web_data_session(s):
                    continue
                s["_Which"] = which
                data.append(s)
        except Exception as e:
            logger.warning(f"[管理] 读取登录会话失败(实例{which}): {e}")
    with _LOGIN_LOCK:
        _LOGIN_CACHE["data"] = data
        _LOGIN_CACHE["at"] = time.time()
        _LOGIN_CACHE["refreshing"] = False


def login_sessions() -> list:
    """未播放的会话（登录后检测黑名单播放器用）。

    与 playing_sessions 合并即覆盖全部会话；网页看数据会话在数据源头被排除，
    所以「看数据不封」不依赖判定层打补丁。TTL/陈旧复用与播放会话一致。
    """
    now = time.time()
    cached = _LOGIN_CACHE.get("data")
    if cached is not None and now - _LOGIN_CACHE.get("at", 0.0) < _LOGIN_TTL:
        return cached
    if cached is not None and now - _LOGIN_CACHE.get("at", 0.0) < _LOGIN_STALE:
        with _LOGIN_LOCK:
            if _LOGIN_CACHE["refreshing"]:
                return cached
            _LOGIN_CACHE["refreshing"] = True
        threading.Thread(target=_refresh_login_sessions, daemon=True, name="login-refresh").start()
        return cached
    _refresh_login_sessions()
    return _LOGIN_CACHE.get("data") or []


def kick_session(session_id: str, reason: str = "管理员强制中止播放", which: int = 1) -> bool:
    try:
        res = _api(which).post(f"/Sessions/{session_id}/Playing/Stop", timeout=8)
        ok = res.status_code in (200, 204)
    except Exception as e:
        logger.warning(f"[管理] 踢出会话失败 {session_id}: {e}")
        ok = False
    if ok:
        audit("kick_session", session_id, reason)
    return ok


# ==============================================================
# 持久拦截：设备级白名单（auth 阶段就挡，客户端重连也没用）
# ==============================================================

# Emby 的「删除设备」只删设备记录，客户端自己保存着 token/账号密码，会在
# 1~2 秒内自动重连 —— 这就是「明明加了黑名单、每 15 秒踢一次，他却一直在
# 播」的原因。真正能持久拦住的只有 Policy.EnableAllDevices=False +
# EnabledDevices 白名单：auth 阶段直接 403，已签发的 token 也当场失效。


def _device_deny_key(user_id: str) -> str:
    return f"devdeny:{user_id}"


# /Devices 全量 2200+ 台 ≈ 600KB / 3~4 秒，踢设备时每次都拉会把守护线程拖死。
# 只缓存 60 秒：够一轮 15 秒守护复用，又不至于拿太旧的清单做减法。
_DEV_CACHE = {"at": 0.0, "which": 0, "data": None}
_DEV_CACHE_LOCK = threading.Lock()
_DEV_CACHE_TTL = 60.0


def _devices_of_user(user_id: str, which: int = 1, refresh: bool = False) -> list:
    """某用户用过的设备记录（含 ReportedDeviceId）。

    注意：Emby 的 `GET /Devices?UserId=xxx` 在这台上会 500
    （"The input string '...' was not in a correct format"），所以只能拉全量
    /Devices 再按 LastUserId 本地过滤。实测有效。
    """
    uid = str(user_id or "").strip()
    if not uid:
        return []
    now = time.time()
    with _DEV_CACHE_LOCK:
        cache_ok = (not refresh
                    and _DEV_CACHE["data"] is not None
                    and _DEV_CACHE["which"] == which
                    and now - _DEV_CACHE["at"] < _DEV_CACHE_TTL)
        cached = _DEV_CACHE["data"]
    if cache_ok:
        items = cached
    else:
        try:
            res = _api(which).get("/Devices", timeout=(3.5, 20.0))
            if res.status_code != 200:
                return []
            body = res.json()
            items = body.get("Items") if isinstance(body, dict) else body
            items = items or []
        except Exception as e:
            logger.warning(f"[管理] 读取设备清单失败(实例{which}): {e}")
            return []
        with _DEV_CACHE_LOCK:
            _DEV_CACHE["at"] = now
            _DEV_CACHE["which"] = which
            _DEV_CACHE["data"] = items
    return [it for it in items if str(it.get("LastUserId") or "") == uid]


def banned_device_ids(user_id: str) -> list:
    """该用户被禁止的设备 DeviceId 列表（存在 client_policy KV 里）。"""
    try:
        from app.core import client_rules as CR
        raw = CR.get_flag(_device_deny_key(user_id), "") or ""
        return [x for x in (v.strip() for v in raw.split(",")) if x]
    except Exception:
        return []


def _save_banned_device_ids(user_id: str, ids) -> list:
    from app.core import client_rules as CR
    uniq = []
    for x in ids:
        x = str(x or "").strip()
        if x and x not in uniq:
            uniq.append(x)
    CR.set_flag(_device_deny_key(user_id), ",".join(uniq))
    return uniq


def _devapp_key(user_id: str, device_id: str) -> str:
    """记录被拒设备对应的客户端归一 key，解除黑名单时才知道该放回哪台设备。"""
    return f"devapp:{user_id}:{device_id}"


def _which_of_user(user_id: str) -> int:
    """该账号在哪台 Emby 上（常规=1 / 追新=2）。"""
    for w in _instances():
        try:
            rr = _api(w).get(f"/Users/{user_id}", timeout=(2.0, 5.0))
            if rr.status_code == 200:
                return w
        except Exception:
            continue
    return 1


def _deny_allowed_list(user_id: str, denied: list, which: int = 1,
                       keep_extra=(), refresh: bool = False) -> list:
    """算出「除被拒设备外还该放行哪些设备」的 EnabledDevices 列表。

    Emby 的 EnabledDevices 认的是**客户端自报的 ReportedDeviceId**，不是
    /Devices 里的数字记录 Id（实测：写记录 Id 连自己那台也 403）。所以这里
    必须回设备表把 ReportedDeviceId 取出来。

    为什么非要算这个：原来 allowed 直接取 policy.EnabledDevices，而
    EnableAllDevices=True 时该字段是空数组 —— 于是「只拦这一台」实际变成
    「该账号所有设备全禁」，他自己的手机/电视也一起进不来，看起来就像
    「封了没用，人家照样用别的端」。
    """
    denied_set = {str(x) for x in (denied or [])}
    # 同一款被封的客户端可能在他手上还有别的设备 ID（手机 + 平板都装了）。
    # 只按 DeviceId 排除会把这些兄弟设备放进白名单，等于留了后门。
    from app.core import client_rules as _CR
    try:
        _bl = _CR.blacklist_keys()
    except Exception:
        _bl = set()

    def _app_blocked(app: str) -> bool:
        if not app:
            return False
        try:
            if _CR.is_web_client(app):
                return False
            if _CR.auto_emby_enabled() and _CR.auto_emby_hit(app):
                return True
            return _CR.key_hit(_CR.canon_app(app), _bl, mode="contains")
        except Exception:
            return False

    out = []
    for d in _devices_of_user(user_id, which=which, refresh=refresh):
        rid = str(d.get("ReportedDeviceId") or "").strip()
        if not rid or rid in denied_set:
            continue
        app = (d.get("AppName") or "").strip()
        # 网页/面板这类管理端不写进设备白名单：写了反而把「网页豁免」变成白名单依赖
        if app in ("EmbyPulse", "Emby Web") or app.lower().find("pulse") >= 0:
            continue
        if _app_blocked(app):
            continue
        if rid not in out:
            out.append(rid)
    # 设备表的 LastUserId 会在踢设备后被清空，光靠它可能算出一份空白的放行清单，
    # 那等于把整个账号锁死。当前会话里还在用的设备一定是他自己的，补进来。
    try:
        for s in (playing_sessions() + login_sessions()):
            if str(s.get("UserId") or "") != str(user_id):
                continue
            if int(s.get("_Which") or 1) != int(which or 1):
                continue
            rid = str(s.get("DeviceId") or "").strip()
            cli = (s.get("Client") or "").lower()
            if not rid or rid in denied_set or rid in out:
                continue
            if "pulse" in cli or cli in ("emby web", "embyweb"):
                continue
            if _app_blocked(s.get("Client") or ""):
                continue
            out.append(rid)
    except Exception:
        pass
    for x in (keep_extra or ()):
        x = str(x or "").strip()
        # keep_extra 只有 DeviceId，查不到客户端名，只做去重与排除
        if x and x not in denied_set and x not in out:
            out.append(x)
    return out


def apply_device_deny(user_id: str, device_id: str, which: int = 1,
                      app_client: str = "") -> dict:
    """把一台设备写进「拒绝名单」，并只放行该账号其余正常设备。

    语义：只关这一台的门，不把整个账号封死。落地形式仍是
    Policy.EnableAllDevices=False + EnabledDevices 白名单（auth 阶段 403），
    但白名单里保留他自己其它设备，所以不会误伤。

    返回里带 `locked_all=True` 表示算不出其它设备、该账号已整号禁连 ——
    这种情况页面要提示管理员，别以为是「只封了一台」。
    """
    did = str(device_id or "").strip()
    if not did:
        return {"ok": False, "message": "缺少 DeviceId"}
    prev = banned_device_ids(user_id)
    denied = []
    for x in list(prev) + [did]:
        x = str(x or "").strip()
        if x and x not in denied:
            denied.append(x)
    holder = {}

    def _m(policy):
        # 已经显式放行过的设备要保住（用户可能在别处 allow_device 过）
        keep = [str(x) for x in (policy.get("EnabledDevices") or []) if str(x) not in denied]
        allowed = _deny_allowed_list(user_id, denied, which=which, keep_extra=keep)
        if not allowed:
            # 设备表有 60 秒缓存，刚登录的新设备可能还没进去。强制刷新一次再算 ——
            # 不刷新就跳过，等于「封了没反应」，用户看到的就是「一直不生效」。
            allowed = _deny_allowed_list(user_id, denied, which=which, keep_extra=keep,
                                         refresh=True)
        if not allowed:
            # 算不出一台可放行的设备 = 一写下去就是「整号禁连」。这跟「封这一台客户端」
            # 是两件事，不能悄悄干。宁可不做持久封禁（本轮照样被踢，守护线程每 15 秒
            # 继续踢），也不要把账号连带锁死。
            holder["locked_all"] = True
            return False
        policy["EnableAllDevices"] = False
        policy["EnabledDevices"] = allowed
        holder["allowed"] = allowed
        return None

    # 统一在账号锁内读取最新策略再合并：避免把并发的其它权限修改（含人工刚保存的）
    # 用旧策略覆盖回去。
    ok, err, _p = _pio.patch(which, user_id, _m, timeout=10, api=_api)
    if holder.get("locked_all"):
        logger.warning(f"[管理] {user_id} 算不出可放行设备，跳过整号锁死式封禁")
        audit("device_deny_skipped", user_id,
              f"device={did} reason=no_allowed_device", source="enforcer")
        return {"ok": False, "message": "该账号没有其它可放行设备，已跳过持久封禁（仅本轮踢出）",
                "locked_all": True, "denied": banned_device_ids(user_id)}
    if not ok:
        # 写 Emby 策略失败时绝不保存 devdeny：以前先记账后写策略，
        # 失败后页面显示「已拒绝」、Emby 实际没封，后续放行计算也被污染。
        return {"ok": False, "message": f"写入设备白名单失败：{err}"}
    # 只有策略真的写成功才落库
    denied = _save_banned_device_ids(user_id, denied)
    try:
        from app.core import client_rules as _CR
        ak = _CR.canon_app(app_client) if app_client else ""
        if ak:
            _CR.set_flag(_devapp_key(user_id, did), ak)
    except Exception:
        pass
    allowed = holder.get("allowed") or []
    audit("device_deny", user_id,
          f"device={did} allowed={len(allowed)} locked_all={'1' if not allowed else '0'}",
          source="enforcer")
    return {"ok": True, "allowed": allowed, "denied": denied,
            "locked_all": not allowed}


def release_device_deny(user_id: str, device_id: str = "", which: int = 1) -> dict:
    """解除设备级拒绝。device_id 为空 = 全部解除并恢复「允许所有设备」。"""
    from app.core import client_rules as CR
    did = str(device_id or "").strip()
    old = banned_device_ids(user_id)
    if did:
        released_ids = [x for x in old if x == did]
        denied = [x for x in old if x != did]
    else:
        released_ids = list(old)
        denied = []
    _save_banned_device_ids(user_id, denied)
    # 清掉被拒设备与客户端的映射，避免后续误释放同客户端的其它账号设备
    for x in released_ids:
        try:
            CR.set_flag(_devapp_key(user_id, x), "")
        except Exception:
            pass

    def _m(policy):
        if not denied:
            policy["EnableAllDevices"] = True
            policy["EnabledDevices"] = []
        else:
            policy["EnableAllDevices"] = False
            policy["EnabledDevices"] = _deny_allowed_list(user_id, denied, which=which)
        return None

    ok, err, _p = _pio.patch(which, user_id, _m, timeout=10, api=_api)
    if not ok:
        return {"ok": False, "message": err}
    audit("device_deny_release", user_id, f"device={did or '*'}", source="manual")
    return {"ok": True, "denied": denied}


def release_device_deny_for_app(app_key: str) -> dict:
    """解除某个客户端（归一 key）造成的所有设备级拒绝。

    背景：命中黑名单时除了踢人，还会把设备写进 Emby 用户策略持久拒绝。
    解除黑名单只删名单表的话，用户仍然 403 连不上（「解除了还是进不来」）。
    这里按落拒绝时记下的 devapp 映射找到对应设备，逐台 release 掉。

    兼容旧记录：没有 devapp 映射时回查该账号设备表，按 AppName 归一 key 匹配。
    """
    from app.core import client_rules as CR
    key = (app_key or "").strip()
    if not key:
        return {"released": 0, "users": 0}
    total, users = 0, 0
    try:
        rows = query_db("SELECT key, value FROM client_policy WHERE key LIKE 'devdeny:%'")
    except Exception:
        rows = []
    for r in rows or []:
        uid = str(r.get("key") or "").split("devdeny:", 1)[-1]
        ids = [x.strip() for x in (str(r.get("value") or "").split(",")) if x.strip()]
        if not ids:
            continue
        hits = []
        for did in ids:
            mapped = ""
            try:
                mapped = CR.get_flag(_devapp_key(uid, did), "") or ""
            except Exception:
                mapped = ""
            if mapped and (mapped == key or CR.key_hit(mapped, {key}, mode="contains")):
                hits.append(did)
        if not hits:
            # 旧记录没有映射：回设备表按 AppName 找
            try:
                w = _which_of_user(uid)
                for d in _devices_of_user(uid, which=w):
                    rd = str(d.get("ReportedDeviceId") or d.get("Id") or "").strip()
                    if rd in ids and rd not in hits:
                        ak = CR.canon_app(d.get("AppName") or "")
                        if ak and (ak == key or CR.key_hit(ak, {key}, mode="contains")):
                            hits.append(rd)
            except Exception:
                pass
        if not hits:
            continue
        users += 1
        try:
            w = _which_of_user(uid)
        except Exception:
            w = int(r.get("which") or 1) if isinstance(r, dict) and r.get("which") else 1
        for did in hits:
            try:
                rr = release_device_deny(uid, did, which=w)
                if rr.get("ok"):
                    total += 1
            except Exception as e:
                logger.warning(f"[管理] 解除设备级拒绝失败 {uid}/{did}: {e}")
    return {"released": total, "users": users}


def kick_device(s: dict, reason: str = "客户端命中管控规则", which: int = None,
                persist: bool = True) -> bool:
    """彻底踢掉一个设备会话：停播 + 注销会话 + 删设备授权 + 设备级拒绝。

    只 Stop/删设备是打不死的：Emby 的「删除设备」只删设备记录，客户端会
    在 1~2 秒内用自己保存的凭证重连（线上实测每 15 秒踢一次、日志刷满，
    但他一直在播）。所以真正落地的处置是第 4 步：把设备写进用户策略的
    设备白名单（EnableAllDevices=False），auth 阶段直接 403，token 当场失效。

    which：会话所在的 Emby 实例。不给就用会话自带的 _Which，最后退回常规。
    persist：是否做「持久封禁」。连带踢（同账号其它端）时必须传 False ——
             那是「打断共享号」而不是「封掉这个人所有设备」。以前连带也持久
             封，结果他用一次 Themby，自己手机/电视上的 Infuse 也一起永久进
             不来，管理员只看到「我一封他，他整个人都没了」。
    """
    w = int(which or s.get("_Which") or 1)
    api = _api(w)
    sid = s.get("Id", "")
    uid = s.get("UserId", "")
    did = s.get("DeviceId", "")
    ok = False
    # 1) 停止播放（kill_session 内部会写 kick_session 审计）
    if sid:
        ok = kick_session(sid, reason, which=w) or ok
    # 2) 注销会话：把用户从会话移除（可重新登录）
    if sid and uid:
        try:
            res = api.post(f"/Sessions/{sid}/Users/{uid}/Delete", timeout=8)
            if res.status_code in (200, 204):
                ok = True
                audit("session_logout", uid, reason)
        except Exception as e:
            logger.warning(f"[管理] 注销会话失败 {sid}: {e}")
    # 3) 删除设备授权：需管理员在 Emby 重新授权才能再连
    if did:
        try:
            res = api.post("/Devices/Delete", params={"Id": did}, timeout=8)
            if res.status_code in (200, 204):
                ok = True
                audit("device_deleted", did, reason)
        except Exception as e:
            logger.warning(f"[管理] 删除设备失败 {did}: {e}")
    # 4) 设备级拒绝（关键）：把它关在门外，重连也进不来
    #    连带踢传 persist=False：只打断这一轮，不往用户策略里写永久拒绝。
    if uid and did and persist:
        try:
            r = apply_device_deny(uid, did, which=w,
                                  app_client=s.get("Client") or "")
            if r.get("ok"):
                ok = True
            else:
                # 失败必须留痕：以前这里只吃 exception，POST 返回非 200 时
                # 一声不响，结果「名单显示已封、人一直在用」，查不到原因。
                logger.warning(f"[管理] 设备级拒绝未生效 {did}: {r.get('message')}")
                audit("device_deny_failed", uid,
                      f"device={did} msg={r.get('message')}", source="enforcer")
        except Exception as e:
            logger.warning(f"[管理] 设备级拒绝失败 {did}: {e}")
            audit("device_deny_failed", uid, f"device={did} err={e}", source="enforcer")
    return ok


def kick_user_sessions(user_id: str, reason: str = "管理员操作", which: int = 1) -> int:
    n = 0
    try:
        for s in list_sessions(which=which):
            if s.get("UserId") == user_id and s.get("NowPlayingItem"):
                if kick_session(s.get("Id", ""), reason, which=which):
                    n += 1
    except Exception:
        pass
    return n


def _all_devices_cached(which: int = 1, ttl: float = 60.0) -> list:
    """全量设备列表（Emby /Devices 一次要拉几千条，约 5 秒）：进程内缓存 60 秒。"""
    now = time.time()
    hit = _DEVICES_CACHE.get(which)
    if hit and now - hit[0] < ttl:
        return hit[1]
    res = _api(which).get("/Devices", timeout=15)
    if res.status_code != 200:
        raise OpError(f"读取设备失败 (HTTP {res.status_code})")
    items = res.json()
    if isinstance(items, dict):  # 部分版本返回 {Items: [...]}
        items = items.get("Items", [])
    items = items or []
    _DEVICES_CACHE[which] = (now, items)
    return items


_DEVICES_CACHE: dict = {}


def list_devices(user_id: str, which: int = 1) -> list:
    """读取某用户用过的设备。

    注意：Emby 的 /Devices?UserId= 只认旧版数字 ID，传 32 位 GUID 会直接 500
    （"The input string ... was not in a correct format."）。这里改为拉全量设备
    再按 LastUserId 过滤，兼容所有 Emby 版本。
    """
    _require_media_server(which)
    try:
        items = _all_devices_cached(which)
    except OpError:
        raise
    except Exception as e:
        raise OpError(f"读取设备失败: {e}")

    target = str(user_id or "").replace("-", "").lower()
    if not target:
        return []
    out = []
    for d in items:
        lu = str(d.get("LastUserId") or "").replace("-", "").lower()
        if lu and lu == target:
            out.append(d)
    return out


def get_device_state(user_id: str, which: int = 1) -> dict:
    """返回 {allow_all, enabled: [deviceId], playback: bool}"""
    policy = _pol(user_id, which)
    return {
        "allow_all": bool(policy.get("EnableAllDevices", True)),
        "enabled": [str(x) for x in (policy.get("EnabledDevices") or [])],
        "playback": bool(policy.get("EnableMediaPlayback", True)),
        "disabled": bool(policy.get("IsDisabled", False)),
    }


def allow_all_devices(key: str, which=None) -> dict:
    w, user = _whom(key, which)
    for tw, tu in [(w, user)] + (_siblings(user, exclude=w) if which is None else []):
        _patched(tu["Id"], lambda p: p.update({"EnableAllDevices": True, "EnabledDevices": []}), which=tw)
    audit("allow_all_devices", user.get("Name", key))
    return {"name": user.get("Name")}


def lock_all_devices(key: str, which=None) -> dict:
    """开启白名单模式并清空名单：等于「一台都不许连」，用 allowdev 逐个放行。"""
    w, user = _whom(key, which)
    for tw, tu in [(w, user)] + (_siblings(user, exclude=w) if which is None else []):
        _patched(tu["Id"], lambda p: p.update({"EnableAllDevices": False, "EnabledDevices": []}), which=tw)
        kick_user_sessions(tu["Id"], reason="设备白名单已开启", which=tw)
    audit("lock_all_devices", user.get("Name", key))
    return {"name": user.get("Name")}


def ban_device(key: str, device_id: str, which=None) -> dict:
    """把设备移出白名单并强制开启白名单模式。"""
    w, user = _whom(key, which)
    got = {}

    def _m(p):
        enabled = [str(x) for x in (p.get("EnabledDevices") or []) if str(x) != str(device_id)]
        p["EnabledDevices"] = enabled
        p["EnableAllDevices"] = False
        got["enabled"] = enabled

    _patched(user["Id"], _m, which=w)
    enabled = got.get("enabled") or []

    for s in list_sessions(which=w):
        if s.get("UserId") == user["Id"] and s.get("DeviceId") == device_id:
            kick_session(s.get("Id", ""), "设备已被封禁", which=w)
            break

    audit("ban_device", user.get("Name", key), str(device_id))
    return {"name": user.get("Name"), "allowed": len(enabled)}


def allow_device(key: str, device_id: str, which=None) -> dict:
    w, user = _whom(key, which)
    got = {}

    def _m(p):
        enabled = [str(x) for x in (p.get("EnabledDevices") or [])]
        if str(device_id) not in enabled:
            enabled.append(str(device_id))
        p["EnabledDevices"] = enabled
        p["EnableAllDevices"] = False
        got["enabled"] = enabled

    _patched(user["Id"], _m, which=w)
    enabled = got.get("enabled") or []
    audit("allow_device", user.get("Name", key), str(device_id))
    return {"name": user.get("Name"), "allowed": len(enabled)}


def set_playback(key: str, allowed: bool, which=None) -> dict:
    """剥夺 / 恢复播放权限。这是 Emby 原生开关，客户端连起播都做不到。"""
    w, user = _whom(key, which)
    for tw, tu in [(w, user)] + (_siblings(user, exclude=w) if which is None else []):
        _patched(tu["Id"], lambda p: p.update({"EnableMediaPlayback": bool(allowed)}), which=tw)
        if not allowed:
            kick_user_sessions(tu["Id"], reason="播放权限已被关闭", which=tw)
    audit("playback_on" if allowed else "playback_off", user.get("Name", key))
    return {"name": user.get("Name"), "allowed": bool(allowed)}


# ==============================================================
# 客户端封禁（按客户端名，反应式踢出）
# ==============================================================

def list_blocked_clients() -> list:
    rows = query_db("SELECT name, created_at, note FROM blocked_clients ORDER BY created_at DESC")
    return [dict(r) for r in rows] if rows else []


def ban_client(name: str, note: str = "") -> dict:
    name = (name or "").strip()
    if not name:
        raise OpError("请提供客户端名称")
    query_db(
        "INSERT OR REPLACE INTO blocked_clients (name, created_at, note) VALUES (?,?,?)",
        (name, datetime.datetime.now().isoformat(timespec="seconds"), note),
    )
    audit("ban_client", name, note)
    kicked = enforce_client_bans()
    return {"name": name, "kicked": kicked}


def unban_client(name: str) -> dict:
    name = (name or "").strip()
    query_db("DELETE FROM blocked_clients WHERE lower(name) = lower(?)", (name,))
    audit("unban_client", name)
    return {"name": name}


def _blocked_set() -> set:
    try:
        rows = query_db("SELECT name FROM blocked_clients")
        return {_norm(r["name"]) for r in rows} if rows else set()
    except Exception:
        return set()


def enforce_client_bans() -> int:
    """按当前管控模式扫描会话，该拦的立即中断播放。返回踢出的数量。

    判定统一走 app.core.client_rules —— 页面、手动扫荡、这个 15 秒守护线程
    必须看到同一套规则，否则会出现「页面说已封、人还在播」。
      · blacklist 模式：命中黑名单才踢；老的 blocked_clients 表继续生效
      · whitelist 模式：不在白名单的一律踢，新客户端记进待确认队列

    只按 Client 判定，不看 DeviceName：白名单模式下按设备名匹配，会把
    「同一台设备换了款客户端」漏掉，也会误伤同名设备。

    黑名单命中按「账号」杀全端：安卓/iOS/鸿蒙/Windows/macOS 任一端用了被封
    客户端，该账号所有会话（含其它端正常客户端）全部踢掉。
    白名单模式的 not_in_whitelist 不连带 —— 那是待确认的新客户端，逐条踢
    即可，否则一个新客户端会误伤该账号所有端。

    双触发：playing_sessions()（正在播放）+ login_sessions()（已登录未播放）。
    这两个来源都会扫**两台** Emby，并给会话打 _Which 标记，因此追新上用
    被封客户端的会话也会被拦（原来只看常规，追新等于没管控）。
    网页看数据（网页客户端 + 无 NowPlayingItem）在 login_sessions 源头被排除，
    因此「看数据不封」成立；网页一旦播放（有 NowPlayingItem）仍照常拦截。
    处置走 kick_device：停播 + 注销会话 + 删设备授权 + 设备级拒绝（持久）。
    """
    from app.core import client_rules as CR

    legacy = _blocked_set()
    mode = CR.get_mode()
    # 自动规则（名字带 emby）在名单为空时也可能命中，不能提前退出
    if mode == CR.MODE_BLACKLIST and not legacy and not CR.blacklist_keys() and not CR.auto_emby_enabled():
        return 0
    # 白名单空的时候绝对不能跑「不在名单就踢」——那等于全服清场。
    # 空名单只可能来自：还没导入、表被清、DB 异常。一律拒绝执行。
    if mode == CR.MODE_WHITELIST and not CR.whitelist_keys():
        logger.warning("[管理] 白名单为空，守护线程跳过拒绝执行")
        return 0

    n = 0
    try:
        # 第一遍：判定每条会话，收集「用了黑名单客户端的账号」。
        # 命中粒度是账号（UserId + 实例）而不是单条会话 —— 这是杀全端的关键。
        # 两台 Emby 的 UserId 是不同的值，所以 key 用 (which, uid)，否则会把
        # 常规的账号连带规则错用到追新的同名账号上。
        rows = []
        offenders: set = set()
        # 双触发：正在播放 + 已登录未播放。同一个会话可能同时出现在两边的
        # 缓存快照里，按 (which, Id) 去重，避免同一设备被踢两次、审计重复。
        seen_ids = set()
        all_sessions = []
        for s in (playing_sessions() + login_sessions()):
            w = int(s.get("_Which") or 1)
            sid = s.get("Id", "")
            dk = (w, sid)
            if sid and dk in seen_ids:
                continue
            if sid:
                seen_ids.add(dk)
            all_sessions.append(s)
        for s in all_sessions:
            client = s.get("Client") or ""
            verdict = CR.decide(client)
            blocked = verdict["verdict"] == "blocked"
            if not blocked and legacy:
                # /adminhelp 的 ban_client 走的是 blocked_clients 表，保留兼容
                c = _norm(client)
                d = _norm(s.get("DeviceName"))
                blocked = any(b and (b == c or b in c or b in d) for b in legacy)
            rows.append((s, client, verdict, blocked))
            # 黑名单命中（含 legacy 旧表）才连带；白名单模式的
            # not_in_whitelist 是待确认新客户端，不进集合。
            if blocked and verdict["reason"] != "not_in_whitelist":
                uid = s.get("UserId") or ""
                if uid:
                    offenders.add((int(s.get("_Which") or 1), uid))

        # 第二遍：命中黑名单的账号 -> 所有端一起踢（含同账号未命中的会话）；
        # 白名单模式未授权 -> 只踢命中那条。
        for s, client, verdict, blocked in rows:
            uid = s.get("UserId") or ""
            w = int(s.get("_Which") or 1)
            cascade = bool(uid and (w, uid) in offenders and not blocked)
            if not blocked and not cascade:
                continue

            sid = s.get("Id", "")
            if blocked and verdict["reason"] == "not_in_whitelist":
                if kick_device(s, f"客户端 {client} 不在白名单，拦截并踢设备", which=w):
                    n += 1
                    try:
                        CR.record_seen(client, verdict="pending")
                    except Exception:
                        pass
                    try:
                        audit_client_block(client, s, verdict.get("reason", "blocked"))
                    except Exception:
                        pass
                continue

            # 真实拦截留痕：谁、哪台设备、哪个客户端、命中原因。
            # 网页看数据在 login_sessions 源头被排除；网页播放（有 NowPlayingItem）
            # 仍会走到这里照常拦截。
            if cascade:
                reason = "blacklist_cascade"
                tip = "同账号其它端命中黑名单，全端踢设备"
            else:
                reason = verdict.get("reason", "blocked")
                if reason == "blacklist_mode":   # legacy 旧封禁表命中
                    reason = "legacy"
                tip = "命中黑名单，踢设备"
            # 持久封禁只对「真正命中的那条会话」做。连带踢只打断当下，
            # 否则同账号的正常设备会被逐台写进永久拒绝名单 —— 那是封号不是封端。
            if kick_device(s, f"客户端 {client} 已被管控拦截（{tip}）", which=w,
                           persist=not cascade):
                n += 1
                try:
                    audit_client_block(client, s, reason)
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"[管理] 客户端封禁扫描异常: {e}")
    return n


def start_enforcer(interval: int = 15):
    """客户端封禁守护线程 + 到期清扫。"""

    def loop():
        tick = 0
        while True:
            try:
                enforce_client_bans()
            except Exception:
                pass

            tick += interval
            if tick % 60 == 0:      # 每分钟把新冒出来的 emby 系客户端补登记进黑名单
                try:
                    from app.core import client_rules as _CR
                    _cli_names = [(s.get("Client") or "") for s in (playing_sessions() + login_sessions())]
                    _CR.auto_seed_blacklist(extra_names=_cli_names)
                except Exception:
                    pass
            if tick >= 300:  # 每 5 分钟扫一次到期账号、弱密码宽限账号
                tick = 0
                try:
                    disable_expired()
                except Exception as e:
                    logger.warning(f"[管理] 到期清扫异常: {e}")
                try:
                    from app.services import weak_pw_guard as _wpg
                    _wpg.enforce_expired()
                    _wpg.remind_pending()
                except Exception as e:
                    logger.warning(f"[弱密码管控] 定时扫描异常: {e}")

            time.sleep(interval)

    t = threading.Thread(target=loop, daemon=True, name="AdminEnforcer")
    t.start()
    logger.info("🛡️ [管理增强] 客户端封禁守护 + 到期清扫 + 弱密码宽限守护已启动")
    return t


def _uid_targets(uid: str, instances=None):
    """把面板规范 uid 展开成 [(which, 该台上的 uid)]，两台都有时两台都要停用。"""
    instances = list(instances or _instances())
    out = []
    try:
        from app.core import emby_multi as _em
        row = _em.link_row_by_uid(uid, q=query_db)
        if row:
            e1 = str(row.get("emby1_id") or "").strip()
            e2 = str(row.get("emby2_id") or "").strip()
            if e1 and 1 in instances:
                out.append((1, e1))
            if e2 and 2 in instances:
                out.append((2, e2))
    except Exception:
        pass
    if not out and 1 in instances:
        out.append((1, uid))
    return out


def _account_targets(uid: str, instances=None) -> list:
    """把一条 users_meta 记录展开成账号在 Emby 上的真实目标 [(which, uid)]。

    通用号（两台都有）返回两台；只有单台的按该用户 Id 实际所属实例返回。
    """
    inst = list(instances or _instances())
    uid = str(uid or "").strip()
    if not uid:
        return []
    try:
        from app.core import personal as _pm
        from app.core import emby_multi as _em
        canon = _pm.canonical_of(uid, q=query_db) or uid
        row = _em.link_row_by_uid(canon, q=query_db)
        if row:
            e1 = str((row.get("emby1_id") if isinstance(row, dict) else row["emby1_id"]) or "").strip()
            e2 = str((row.get("emby2_id") if isinstance(row, dict) else row["emby2_id"]) or "").strip()
            out = []
            if e1 and 1 in inst:
                out.append((1, e1))
            if e2 and 2 in inst:
                out.append((2, e2))
            if out:
                return out
        w = _pm.instance_of(uid, q=query_db) or 1
        return [(w, uid)] if w in inst else []
    except Exception:
        return [(1, uid)] if 1 in inst else []


def disable_expired(instances=None) -> int:
    """把已过期的账号真正停用（默认扫两台 Emby）。

    到期时间账号共享（通用号两台一致），所以过期时该账号在几台 Emby 上
    存在就一起停用；单个账号仍只停自己那台。
    """
    rows = query_db(
        "SELECT user_id, expire_date FROM users_meta WHERE expire_date IS NOT NULL AND expire_date != ''"
    )
    if not rows:
        return 0

    inst = list(instances or _instances())
    today = _today().strftime("%Y-%m-%d")
    n = 0
    seen = set()
    for r in rows:
        if str(r["expire_date"])[:10] >= today:
            continue
        uid = str(r["user_id"] or "")
        try:
            from app.core import personal as _pm
            canon = _pm.canonical_of(uid, q=query_db) or uid
        except Exception:
            canon = uid
        if canon in seen:
            continue
        # 以账号共享到期（canonical 行）为准
        eff = r["expire_date"]
        try:
            crow = query_db("SELECT expire_date FROM users_meta WHERE user_id = ?", (canon,), one=True)
            if crow and dict(crow).get("expire_date"):
                eff = dict(crow).get("expire_date")
        except Exception:
            pass
        if str(eff)[:10] >= today:
            continue
        seen.add(canon)
        row_targets = _account_targets(canon, inst)
        if not row_targets:
            continue
        done_any = False
        disabled_ids = []
        for which, target_uid in row_targets:
            try:
                _st = {"changed": False}

                def _m(p, _st=_st):
                    if p.get("IsDisabled"):
                        return False
                    p["IsDisabled"] = True
                    _st["changed"] = True
                    return None

                ok, err, _p = _patch_pol(target_uid, _m, which=which)
                if not ok:
                    raise OpError(err)
                if _st["changed"]:
                    kick_user_sessions(target_uid, reason="账号到期自动停用", which=which)
                done_any = True
                disabled_ids.append(target_uid)
            except Exception as e:
                logger.warning(f"[管理] 停用到期账号 {uid}(实例{which}) 失败: {e}")
        if done_any:
            try:
                ids = list(dict.fromkeys([canon, uid] + disabled_ids))
                marks = ",".join("?" for _ in ids)
                query_db("UPDATE users_meta SET risk_level = 'expired' WHERE user_id IN (%s)" % marks,
                         tuple(ids))
            except Exception:
                pass
            audit("auto_disable_expired", uid, str(eff), source="daemon")
            n += 1
    if n:
        logger.info(f"⏳ [管理增强] 已自动停用 {n} 个到期账号")
    return n


# ==============================================================
# 诊断：为什么他还能播？
# ==============================================================

def diagnose(key: str, which=None) -> dict:
    w, user = _whom(key, which)
    uid = user["Id"]
    meta = get_meta(uid)
    state = get_device_state(uid, which=w)

    reasons: list = []
    if state["disabled"]:
        reasons.append("账号当前是停用状态，理论上登录就会失败")
    else:
        reasons.append("账号是启用状态")

    if not state["playback"]:
        reasons.append("播放权限（EnableMediaPlayback）已关闭，客户端无法起播")
    else:
        reasons.append("播放权限是开着的 —— 这是他能播的直接原因之一")

    if state["allow_all"]:
        reasons.append("设备限制未开启（EnableAllDevices=true），任何设备都能连")
    else:
        reasons.append(f"设备白名单已开启，当前允许 {len(state['enabled'])} 台设备")

    expire = meta.get("expire_date")
    if expire:
        overdue = str(expire)[:10] < _today().strftime("%Y-%m-%d")
        reasons.append(f"到期日 {expire}（{'已过期' if overdue else '未到期'}）")
    else:
        reasons.append("没有设置到期日")

    blocked = _blocked_set()
    if blocked:
        reasons.append("被禁客户端：" + "、".join(sorted(blocked)))

    sessions = []
    try:
        for s in playing_sessions():
            if s.get("UserId") == uid:
                sessions.append(
                    {
                        "device": s.get("DeviceName"),
                        "client": s.get("Client"),
                        "item": (s.get("NowPlayingItem") or {}).get("Name"),
                    }
                )
    except Exception:
        pass

    return {
        "user": user.get("Name"),
        "id": uid,
        "state": state,
        "reasons": reasons,
        "sessions": sessions,
        "meta": meta,
    }


# ==============================================================
# 邀请码
# ==============================================================

_invite_cols_ready = False


def ensure_invite_cols() -> bool:
    """给 invitations 补 created_by（记录这枚码是谁用茉莉币换的）。"""
    global _invite_cols_ready
    if _invite_cols_ready:
        return True
    _invite_cols_ready = True
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(invitations)").fetchall()]
        if cols and "created_by" not in cols:
            conn.execute("ALTER TABLE invitations ADD COLUMN created_by TEXT")
            conn.commit()
            logger.info("[邀请码] invitations.created_by 已添加")
        if cols and "emby_scope" not in cols:
            conn.execute("ALTER TABLE invitations ADD COLUMN emby_scope TEXT DEFAULT '1'")
            conn.commit()
            logger.info("[邀请码] invitations.emby_scope 已添加")
        conn.close()
    except Exception as e:
        logger.warning(f"[邀请码] 表结构升级失败: {e}")
    return True


def gen_invites(days: int, count: int = 1, template_user_id: Optional[str] = None,
                created_by: Optional[str] = None, emby_scope: str = "1") -> list:
    """生成邀请码。emby_scope：1=仅常规 / 2=仅追新 / both=通用（两台同名建号）。

    追新未配置时：仅追新直接拒绝；通用降级为仅常规（与网页注册口径一致）。
    """
    count = max(1, min(int(count), 20))
    scope = str(emby_scope or "1").strip().lower()
    if scope not in ("1", "2", "both"):
        scope = "1"
    from app.core import emby_multi as _em
    if scope in ("2", "both") and not _em.emby2_configured():
        if scope == "2":
            raise OpError("追新 Emby 未配置，不能生成仅追新邀请码")
        scope = "1"
    codes = []
    ensure_invite_cols()
    now = datetime.datetime.now().isoformat(timespec="seconds")
    for _ in range(count):
        code = secrets.token_hex(3)
        query_db(
            "INSERT INTO invitations (code, days, created_at, template_user_id, created_by, emby_scope) "
            "VALUES (?,?,?,?,?,?)",
            (code, days, now, template_user_id, created_by, scope),
        )
        codes.append(code)
    audit("gen_invites", f"{count} 个", f"days={days} scope={scope} by={created_by or 'admin'}")
    return codes
