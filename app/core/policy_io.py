"""Emby 用户 Policy 统一写入通道。

背景（线上真实踩过的坑）：
1. Emby 的 ``POST /emby/Users/{id}/Policy`` 是整份覆盖写入，只提交局部字段
   （例如只 POST ``{"IsDisabled": False}``）会把其余权限（下载/播放/设备白名单…）
   全部清空 —— 用户看到的就是「管理员改完权限又自动变回默认」。
2. 面板保存、批量套用模板、到期/弱密码自动停用、设备封禁、积分续期解停等多条
   路径都会改同一份 Policy，各自「读取 → 修改 → 回写」时会互相覆盖
   （last-write-wins：读到的是旧策略，写回时把别人刚改的字段盖掉）。

因此所有 Policy 写入统一走本模块：
- 同一实例同一账号加锁串行（不同账号互不阻塞）；
- 锁内重新读取最新 Policy，由 ``mutate(policy)`` 原地合并修改，再整份回写；
- 读取/写入失败返回明确错误，调用方据此记日志、提示用户、保留待重试，
  绝不静默当作成功。
"""

import logging
import threading
from contextlib import contextmanager

from app.core import emby_multi as em

logger = logging.getLogger("uvicorn")


class _KeyedLocks:
    """按账号键分段的可重入锁：不同账号互不阻塞，同账号严格串行。"""

    def __init__(self):
        self._guard = threading.Lock()
        self._slots = {}

    @contextmanager
    def hold(self, key):
        with self._guard:
            slot = self._slots.get(key)
            if slot is None:
                slot = [threading.RLock(), 0]
                self._slots[key] = slot
            slot[1] += 1
            lock = slot[0]
        lock.acquire()
        try:
            yield
        finally:
            try:
                lock.release()
            except Exception:
                pass
            with self._guard:
                slot[1] -= 1
                if slot[1] <= 0:
                    self._slots.pop(key, None)


_LOCKS = _KeyedLocks()


def norm_which(which) -> int:
    """台号归一化：2/emby2/second → 2，其余 → 1。"""
    try:
        return 2 if str(which).strip() in ("2", "emby2", "second") else 1
    except Exception:
        return 1


def which_label(which) -> str:
    return "追新" if norm_which(which) == 2 else "常规"


def _adapter_of(api, which):
    if api is not None:
        return api(norm_which(which))
    return em.adapter_of(norm_which(which))


def _lock_key(which, uid) -> str:
    return f"{norm_which(which)}:{str(uid or '').strip()}"


def fetch(which, uid, timeout=10, api=None):
    """读取最新 Policy：返回 (policy|None, err)。policy 为 None 时 err 说明原因。"""
    w = norm_which(which)
    uid_s = str(uid or "").strip()
    if not uid_s:
        return None, "缺少用户 Id"
    try:
        res = _adapter_of(api, w).get(f"/Users/{uid_s}", timeout=timeout)
    except Exception as e:
        return None, f"读取失败: {e}"
    code = getattr(res, "status_code", None)
    if code != 200:
        return None, f"读取失败 HTTP {code}"
    try:
        p = (res.json() or {}).get("Policy") or {}
    except Exception as e:
        return None, f"读取失败（响应解析异常）: {e}"
    if not isinstance(p, dict):
        return None, "读取失败（Policy 格式异常）"
    return p, ""


def _write_raw(w, uid_s, policy, timeout, api):
    try:
        res = _adapter_of(api, w).post(f"/Users/{uid_s}/Policy",
                                       json=policy if isinstance(policy, dict) else {},
                                       timeout=timeout)
    except Exception as e:
        return False, f"写入失败: {e}"
    code = getattr(res, "status_code", None)
    if code in (200, 204):
        return True, ""
    return False, f"写入失败 HTTP {code}"


def write(which, uid, policy, timeout=12, api=None):
    """整份回写 Policy（加账号锁，保证不与并发的 patch 交错）：返回 (ok, err)。"""
    w = norm_which(which)
    uid_s = str(uid or "").strip()
    if not uid_s:
        return False, "缺少用户 Id"
    with _LOCKS.hold(_lock_key(w, uid_s)):
        return _write_raw(w, uid_s, policy, timeout, api)


def patch(which, uid, mutate, timeout=10, api=None):
    """锁内「读最新 Policy → mutate → 整份回写」。

    ``mutate(policy)`` 原地修改 policy（也可返回新 dict 替换）；
    返回 ``False`` 表示判定无需写入（跳过 POST）。
    返回 (ok, err, policy)：ok=True 时 policy 为最终生效的策略（跳过写入时为当前最新策略）。
    """
    w = norm_which(which)
    uid_s = str(uid or "").strip()
    if not uid_s:
        return False, "缺少用户 Id", None
    with _LOCKS.hold(_lock_key(w, uid_s)):
        p, err = fetch(w, uid_s, timeout=timeout, api=api)
        if p is None:
            logger.warning(f"[策略写入] {which_label(w)}用户 {uid_s} {err}")
            return False, err, None
        try:
            ret = mutate(p)
        except Exception as e:
            logger.warning(f"[策略写入] {which_label(w)}用户 {uid_s} 修改策略异常: {e}")
            return False, f"修改策略失败: {e}", p
        if ret is False:
            return True, "", p
        if isinstance(ret, dict):
            p = ret
        ok, werr = _write_raw(w, uid_s, p, max(int(timeout or 10), 12), api)
        if not ok:
            logger.warning(f"[策略写入] {which_label(w)}用户 {uid_s} {werr}")
            return False, werr, p
        return True, "", p


def set_fields(which, uid, fields, timeout=10, api=None):
    """把若干字段合并进最新 Policy 回写（其余字段保持不变）。返回 (ok, err, policy)。"""
    fields = dict(fields or {})

    def _m(p):
        p.update(fields)

    return patch(which, uid, _m, timeout=timeout, api=api)


def set_disabled(which, uid, disabled, clear_lockout=True, timeout=10, api=None):
    """只启停账号（保留其余全部权限）；状态已一致时跳过写入。返回 (ok, err, policy)。"""
    want = bool(disabled)

    def _m(p):
        if bool(p.get("IsDisabled")) == want:
            return False
        p["IsDisabled"] = want
        if not want and clear_lockout:
            p["LoginAttemptsBeforeLockout"] = -1
        return None

    return patch(which, uid, _m, timeout=timeout, api=api)
