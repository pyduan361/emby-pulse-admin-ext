"""注册入口权限策略（唯一口径）。

规则：
- 普通（免邀请码）注册：只有管理员在后台开启「开放注册入口」（cfg.open_reg=1），
  或开启限时「定时注册」（cfg.timing_end 未过期）后才允许；
- 未开启时：网页登录页不显示注册入口；机器人菜单保留「👑 创建账户」按钮，
  但点击后与普通注册请求一样在后端被拒绝，并返回 REGISTER_CLOSED_MSG；
- 邀请码注册不受该开关影响：只要邀请码存在、未过期且还有剩余次数，
  未开放注册时也仍可完成注册。
- 开放注册名额：cfg.reg_limit（0=不限）或定时注册的 timing_total（0=不限），
  按 Emby 现有用户总数封顶；邀请码注册按邀请码自己的 max_uses 计，不占这个名额。
"""
from __future__ import annotations

import time

from app.core.config import cfg

REGISTER_CLOSED_MSG = "用户注册暂未开放，请使用邀请码注册"
REGISTER_QUOTA_FULL_MSG = "当前开放注册名额已满，请使用邀请码注册或联系管理员"


def _truthy(v) -> bool:
    if isinstance(v, bool):
        return v
    return str(v if v is not None else "0").strip().lower() in ("1", "true", "on", "yes")


def open_reg_enabled() -> bool:
    """后台「开放注册入口」开关（open_reg）。"""
    return _truthy(cfg.get("open_reg"))


def timing_end_ts() -> float:
    try:
        return float(cfg.get("timing_end") or 0)
    except (TypeError, ValueError):
        return 0.0


def timing_active() -> bool:
    """限时注册是否还在有效期内。"""
    return timing_end_ts() > time.time()


def registration_open() -> bool:
    """普通注册入口当前是否允许（自由注册开关开着，或定时注册进行中）。"""
    return open_reg_enabled() or timing_active()


def open_days() -> int:
    """普通开放注册/自助建号的默认有效期（天）。"""
    try:
        n = int(cfg.get("open_days") or 0)
    except (TypeError, ValueError):
        n = 0
    return n if n > 0 else 30


def reg_limit() -> int:
    """普通开放注册的总人数上限，0 = 不限。"""
    try:
        return int(cfg.get("reg_limit") or 0)
    except (TypeError, ValueError):
        return 0


def timing_total() -> int:
    """定时注册的总人数上限，0 = 不限（以 Emby 现有用户总数计）。"""
    try:
        return int(cfg.get("timing_total") or 0)
    except (TypeError, ValueError):
        return 0


def emby_user_total() -> int:
    """Emby 现有用户总数；走统一缓存，失败返回 0（由后续建号接口兜底）。"""
    try:
        from app.core.users_cache import get_users
        users, _err = get_users()
        if users is not None:
            return len(users)
    except Exception:
        pass
    return 0


def open_registration_cap() -> int:
    """当前普通注册的人数上限（0 = 不限）。定时注册优先于 reg_limit。"""
    if timing_active():
        t = timing_total()
        if t > 0:
            return t
    return reg_limit()


def open_registration_full() -> bool:
    """普通注册名额是否已满（不限名额时永远 False）。"""
    cap = open_registration_cap()
    if cap <= 0:
        return False
    return emby_user_total() >= cap
