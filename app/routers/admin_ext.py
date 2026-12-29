"""管理增强 REST 接口。

与 Telegram 命令共用 admin_ops 这一层，方便脚本、第三方面板或自动化调用。
鉴权沿用项目原有的 session 登录态（和 /api/manage/* 一致）。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.core.config import cfg
from app.core.database import query_db
from app.services import admin_ops
from app.services.admin_ops import OpError

router = APIRouter()
logger = logging.getLogger("uvicorn")


def _guard(request: Request):
    user = request.session.get("user")
    if not user:
        raise OpError("未登录")
    # 纵深防御：后台会话只应属于管理员。即便将来有人给普通用户开了后台登录，
    # 这里也不会把建号/删号/封设备的能力顺带放出去。
    if not user.get("is_admin"):
        raise OpError("无权限：仅限管理员")


def _ok(data=None, **kw):
    body = {"status": "success"}
    if data is not None:
        body["data"] = data
    body.update(kw)
    return body


def _err(e):
    return {"status": "error", "message": str(e)}


# ---------------- 模型 ----------------

class NewUserBody(BaseModel):
    name: str
    days: Optional[int] = None
    password: Optional[str] = None
    max_concurrent: Optional[int] = None
    template: Optional[str] = None
    is_vip: bool = False


class UserBody(BaseModel):
    user: str


class ResetBody(BaseModel):
    user: str
    password: Optional[str] = None


class RenewBody(BaseModel):
    user: str
    days: int


class ExpireBody(BaseModel):
    user: str
    date: str


class DisableBody(BaseModel):
    user: str
    disabled: bool


class ConcurrentBody(BaseModel):
    user: str
    max_concurrent: int
    # 1=常规 / 2=追新；不传按账号定位（常规优先）。并发上限按台独立，只写目标这台
    which: Optional[int] = None


class DeviceBody(BaseModel):
    user: str
    device_id: str


class LockBody(BaseModel):
    user: str
    locked: bool


class PlaybackBody(BaseModel):
    user: str
    allowed: bool


class KickBody(BaseModel):
    session_id: str


class ClientBody(BaseModel):
    name: str


class InviteBody(BaseModel):
    days: int
    count: int = 1
    template: Optional[str] = None


# ---------------- 概览 ----------------

@router.get("/api/ext/overview")
def ext_overview(request: Request):
    try:
        _guard(request)
        users = admin_ops.list_emby_users()
        playing = admin_ops.playing_sessions()
        blocked = admin_ops.list_blocked_clients()
        try:
            # 通用账号两台各存一份到期日：按账号去重，避免同一个人算两次
            expired = query_db(
                "SELECT COUNT(*) AS n FROM ("
                " SELECT COALESCE((SELECT l.primary_id FROM emby_user_links l"
                "   WHERE l.primary_id = m.user_id OR l.emby1_id = m.user_id OR l.emby2_id = m.user_id LIMIT 1),"
                "   m.user_id) AS acct"
                " FROM users_meta m"
                " WHERE m.expire_date IS NOT NULL AND m.expire_date != '' AND m.expire_date < ?"
                " GROUP BY acct)",
                (admin_ops.today_str(),), one=True,
            )
        except Exception:
            expired = query_db(
                "SELECT COUNT(*) AS n FROM users_meta WHERE expire_date IS NOT NULL AND expire_date != '' AND expire_date < ?",
                (admin_ops.today_str(),), one=True,
            )
        return _ok({
            "users": len(users),
            "playing": len(playing),
            "blocked_clients": len(blocked),
            "expired": (dict(expired).get("n") if expired else 0),
            "risk_auto_action": cfg.get("risk_auto_action", "off"),
        })
    except OpError as e:
        return _err(e)
    except Exception as e:
        logger.error(f"[扩展接口] 概览失败: {e}")
        return _err(e)


# ---------------- 账号 ----------------

@router.get("/api/ext/users")
def ext_users(request: Request, kw: str = ""):
    try:
        _guard(request)
        users = admin_ops.list_emby_users()
        if kw:
            users = [u for u in users if kw.lower() in str(u.get("Name", "")).lower()]

        # 一次取回全部 users_meta 建 map：原来 546 个账号逐个 get_meta() 要开 546 次 SQLite 连接（实测 1.1s）
        meta_map = {}
        try:
            for row in (query_db("SELECT * FROM users_meta") or []):
                try:
                    meta_map[str(row["user_id"])] = dict(row)
                except Exception:
                    continue
        except Exception:
            meta_map = {}

        out = []
        for u in sorted(users, key=lambda x: str(x.get("Name", "")).lower()):
            meta = meta_map.get(str(u.get("Id"))) or admin_ops.get_meta(u.get("Id"))
            policy = u.get("Policy") or {}
            out.append({
                "id": u.get("Id"),
                "name": u.get("Name"),
                "disabled": bool(policy.get("IsDisabled")),
                "admin": bool(policy.get("IsAdministrator")),
                "expire": meta.get("expire_date"),
                "max_concurrent": meta.get("max_concurrent"),
                "is_vip": bool(meta.get("is_vip")),
                "playback": bool(policy.get("EnableMediaPlayback", True)),
                "allow_all_devices": bool(policy.get("EnableAllDevices", True)),
                "enabled_devices": len(policy.get("EnabledDevices") or []),
            })
        return _ok(out)
    except OpError as e:
        return _err(e)


@router.post("/api/ext/user/new")
def ext_user_new(body: NewUserBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.create_user(
            body.name, body.days, body.password, body.max_concurrent, body.template, body.is_vip
        ))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/user/reset")
def ext_user_reset(body: ResetBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.reset_password(body.user, body.password))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/user/renew")
def ext_user_renew(body: RenewBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.renew_user(body.user, body.days))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/user/expire")
def ext_user_expire(body: ExpireBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.set_expire(body.user, body.date))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/user/disable")
def ext_user_disable(body: DisableBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.set_disabled(body.user, body.disabled))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/user/concurrent")
def ext_user_concurrent(body: ConcurrentBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.set_concurrent(body.user, body.max_concurrent, which=body.which))
    except OpError as e:
        return _err(e)


@router.delete("/api/ext/user/{user}")
def ext_user_delete(user: str, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.delete_user(user))
    except OpError as e:
        return _err(e)


# ---------------- 设备 ----------------

@router.get("/api/ext/devices/{user}")
def ext_devices(user: str, request: Request):
    try:
        _guard(request)
        u = admin_ops.resolve_user(user)
        devices = admin_ops.list_devices(u["Id"])
        st = admin_ops.get_device_state(u["Id"])
        allowed = set(st["enabled"])
        rows = [{
            "id": d.get("Id"),
            "name": d.get("Name") or d.get("DeviceName"),
            "app": d.get("AppName"),
            "last_activity": d.get("DateLastActivity") or d.get("LastActivityDate"),
            "allowed": st["allow_all"] or str(d.get("Id")) in allowed,
        } for d in devices]
        return _ok({"user": u.get("Name"), "state": st, "devices": rows})
    except OpError as e:
        return _err(e)


@router.post("/api/ext/device/ban")
def ext_device_ban(body: DeviceBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.ban_device(body.user, body.device_id))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/device/allow")
def ext_device_allow(body: DeviceBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.allow_device(body.user, body.device_id))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/device/lock")
def ext_device_lock(body: LockBody, request: Request):
    try:
        _guard(request)
        if body.locked:
            return _ok(admin_ops.lock_all_devices(body.user))
        return _ok(admin_ops.allow_all_devices(body.user))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/playback")
def ext_playback(body: PlaybackBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.set_playback(body.user, body.allowed))
    except OpError as e:
        return _err(e)


# ---------------- 会话 ----------------

@router.get("/api/ext/sessions")
def ext_sessions(request: Request):
    try:
        _guard(request)
        # 前端只展示正在播放的会话（.filter(s => s.playing)）。原来这里调 list_sessions() 每次
        # 全量拉 /Sessions（2~3.7s、不带 ActiveWithinSeconds、无缓存），和概览刚拉过的数据重复。
        # 改用 playing_sessions()：复用 15s 缓存 + ActiveWithinSeconds=3600，返回字段口径不变。
        rows = [{
            "id": s.get("Id"),
            "user": s.get("UserName"),
            "user_id": s.get("UserId"),
            "device": s.get("DeviceName"),
            "client": s.get("Client"),
            "item": (s.get("NowPlayingItem") or {}).get("Name"),
            "last_activity": s.get("LastActivityDate"),
            "playing": bool(s.get("NowPlayingItem")),
        } for s in admin_ops.playing_sessions()]
        return _ok(rows)
    except OpError as e:
        return _err(e)


@router.post("/api/ext/kick")
def ext_kick(body: KickBody, request: Request):
    try:
        _guard(request)
        return _ok({"kicked": admin_ops.kick_session(body.session_id, "后台手动踢出")})
    except OpError as e:
        return _err(e)


# ---------------- 客户端封禁 ----------------

@router.get("/api/ext/clients")
def ext_clients(request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.list_blocked_clients())
    except OpError as e:
        return _err(e)


@router.post("/api/ext/clients/ban")
def ext_client_ban(body: ClientBody, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.ban_client(body.name))
    except OpError as e:
        return _err(e)


@router.delete("/api/ext/clients/{name}")
def ext_client_unban(name: str, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.unban_client(name))
    except OpError as e:
        return _err(e)


# ---------------- 诊断 / 邀请 / 审计 ----------------

@router.get("/api/ext/why/{user}")
def ext_why(user: str, request: Request):
    try:
        _guard(request)
        return _ok(admin_ops.diagnose(user))
    except OpError as e:
        return _err(e)


@router.post("/api/ext/invites")
def ext_invites(body: InviteBody, request: Request):
    try:
        _guard(request)
        return _ok({"codes": admin_ops.gen_invites(body.days, body.count, body.template)})
    except OpError as e:
        return _err(e)


@router.get("/api/ext/audit")
def ext_audit(request: Request, limit: int = 50):
    try:
        _guard(request)
        rows = query_db(
            "SELECT action, target, detail, source, created_at FROM admin_audit ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        )
        return _ok([dict(r) for r in rows] if rows else [])
    except OpError as e:
        return _err(e)
