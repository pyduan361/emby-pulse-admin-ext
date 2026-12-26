"""单面板多 Emby：两台 Emby 同名用户合并管理的核心工具。

设计要点：
- 用户名（忽略大小写与首尾空白）是两台 Emby 之间的合并键：同名即同一用户，面板只管理一份。
- 面板主键沿用「常规 Emby 的用户 Id」作为规范身份（primary_id）；追新同名账号的 Id
  只作为「另一台是否存在」的映射，权益（users_meta）只存一份。
- 追新未配置（emby2_host / emby2_api_key 为空）时，所有能力退化为单台行为，保持旧逻辑兼容。
"""
import datetime
import logging
import re
import threading

import requests

from app.core.config import cfg
from app.core.database import query_db
from app.core.media_adapter import media_api, media_api2

logger = logging.getLogger("uvicorn")


def _norm(name) -> str:
    """用户名归一化：去首尾空白 + 忽略大小写。"""
    return str(name or "").strip().lower()


def emby2_configured() -> bool:
    """追新 Emby 是否配置完整（host 与 api_key 都有）。"""
    try:
        return bool((cfg.get("emby2_host") or "").strip() and (cfg.get("emby2_api_key") or "").strip())
    except Exception:
        return False


def adapter_of(which):
    """按台号取适配器：1/'1'/'emby1'/None → 常规；2/'2'/'emby2' → 追新。"""
    try:
        if str(which).strip() in ("2", "emby2", "second"):
            return media_api2
    except Exception:
        pass
    return media_api


def raw_host_key(which=1):
    """取某台 Emby 的 (host, api_key)；追新未配置时返回 ('', '')。"""
    if str(which).strip() == "2":
        return (str(cfg.get("emby2_host") or "").strip().rstrip('/'),
                str(cfg.get("emby2_api_key") or "").strip())
    return (str(cfg.get("emby_host") or "").strip().rstrip('/'),
            str(cfg.get("emby_api_key") or "").strip())


def public_host_of(which=1) -> str:
    """对外展示用的地址：追新优先 emby2_public_url，其次 emby2_host。"""
    if str(which).strip() == "2":
        h = (cfg.get("emby2_public_url") or cfg.get("emby2_host") or "").strip()
        return h.rstrip('/')
    return str(cfg.get("emby_public_host") or cfg.get("emby_host") or "").strip().rstrip('/')


def _auth_headers() -> dict:
    """登录/鉴权用请求头（按 server_type 区分 Jellyfin/Emby）。"""
    st = str(cfg.get("server_type", "emby") or "emby").lower()
    if st == "jellyfin":
        return {"X-Emby-Authorization": 'MediaBrowser Client="EmbyPulse", Device="Web", DeviceId="EmbyPulse", Version="1.0.0"'}
    return {"X-Emby-Authorization": 'MediaBrowser Client="EmbyPulse", Device="Web", DeviceId="EmbyPulse", Version="1.0.0"'}


def authenticate_which(username: str, password: str, which=1):
    """在指定台 Emby 上用用户名密码登录，成功返回响应 JSON，否则返回 None。"""
    host, key = raw_host_key(which)
    if not host:
        return None
    try:
        if str(which).strip() == "2":
            # 追新：优先走 media_api2（动态读取 emby2_*），未配置时会抛异常
            if not emby2_configured():
                return None
            res = media_api2.post(
                "/Users/AuthenticateByName",
                json={"Username": username, "Pw": password},
                headers=_auth_headers(),
                timeout=10,
            )
        else:
            st = str(cfg.get("server_type", "emby") or "emby").lower()
            path = "/Users/AuthenticateByName" if st == "jellyfin" else "/emby/Users/AuthenticateByName"
            res = requests.post(
                f"{host}{path}",
                json={"Username": username, "Pw": password},
                headers=_auth_headers(),
                timeout=10,
            )
        if res.status_code == 200:
            return res.json() or {}
    except Exception:
        pass
    return None


# ==========================================
# 同名映射表 emby_user_links
# ==========================================
def ensure_links_schema(q=None):
    """确保 emby_user_links 表存在（老库/测试环境兜底）。"""
    try:
        (q or query_db)(
            "CREATE TABLE IF NOT EXISTS emby_user_links ("
            "name TEXT PRIMARY KEY, name_key TEXT, emby1_id TEXT, emby2_id TEXT, "
            "primary_id TEXT, updated_at TEXT)"
        )
    except Exception:
        pass


def link_row(name: str, q=None):
    """按用户名（忽略大小写）查映射行，返回 dict 或 None。"""
    key = _norm(name)
    if not key:
        return None
    _q = q or query_db
    try:
        ensure_links_schema(_q)
        row = _q("SELECT * FROM emby_user_links WHERE name_key = ?", (key,), one=True)
        if row is None:
            row = _q("SELECT * FROM emby_user_links WHERE name = ?", (str(name or "").strip(),), one=True)
        return dict(row) if row is not None else None
    except Exception:
        return None


def link_row_by_uid(uid: str, q=None):
    """按任意一台的 user_id 反查映射行（dict 或 None）。"""
    u = str(uid or "").strip()
    if not u:
        return None
    _q = q or query_db
    try:
        ensure_links_schema(_q)
        row = _q(
            "SELECT * FROM emby_user_links WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ?",
            (u, u, u), one=True)
        return dict(row) if row is not None else None
    except Exception:
        return None


_KEEP = object()


def _save_link(name: str, emby1_id=_KEEP, emby2_id=_KEEP, primary_id=_KEEP, q=None):
    """写入/更新同名映射行。

    未传入（_KEEP）的字段保留原值；显式传 None 表示「该台已不存在，要清空」。
    """
    nm = str(name or "").strip()
    key = _norm(nm)
    if not key:
        return
    _q = q or query_db
    try:
        ensure_links_schema(_q)
        old = link_row(nm, _q) or {}
        e1 = old.get("emby1_id") if emby1_id is _KEEP else emby1_id
        e2 = old.get("emby2_id") if emby2_id is _KEEP else emby2_id
        pid = old.get("primary_id") if primary_id is _KEEP else primary_id
        if not pid:
            pid = e1 or e2 or ""
        _q(
            "INSERT INTO emby_user_links (name, name_key, emby1_id, emby2_id, primary_id, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(name) DO UPDATE SET name_key=excluded.name_key, emby1_id=excluded.emby1_id, "
            "emby2_id=excluded.emby2_id, primary_id=excluded.primary_id, updated_at=excluded.updated_at",
            (old.get("name") or nm, key, e1 or None, e2 or None, pid or None,
             datetime.datetime.now().isoformat()),
        )
    except Exception as e:
        logger.warning(f"[多Emby] 保存同名映射失败 name={nm}: {e}")


def _forget_link(name: str, q=None):
    try:
        (q or query_db)("DELETE FROM emby_user_links WHERE name_key = ?", (_norm(name),))
    except Exception:
        pass


def clear_links():
    """测试/重置用：清空映射表。"""
    try:
        query_db("DELETE FROM emby_user_links")
    except Exception:
        pass


def canonical_uid(uid: str, name: str = "", q=None) -> str:
    """把会话里的 Emby 用户 Id 归一到面板规范主键（users_meta.user_id）。

    - 映射表里能按用户名找到 → 返回映射的 primary_id（两台同名只挂一份权益）；
    - 否则按 uid 反查映射（emby1_id / emby2_id / primary_id）；
    - 都没有 → 原样返回 uid（单台旧数据兼容）。
    """
    uid = str(uid or "").strip()
    _q = q or query_db
    if name:
        try:
            row = link_row(name, _q)
            if row and str(row.get("primary_id") or "").strip():
                return str(row.get("primary_id") or "").strip()
        except Exception:
            pass
    if uid:
        try:
            row = _q(
                "SELECT primary_id FROM emby_user_links WHERE primary_id = ? OR emby1_id = ? OR emby2_id = ?",
                (uid, uid, uid), one=True)
            if row is not None:
                pid = str((dict(row) if not isinstance(row, dict) else row).get("primary_id") or "").strip()
                if pid:
                    return pid
        except Exception:
            pass
    return uid


def status_of_name(name: str) -> str:
    """按映射表返回所在 Emby 状态文案：仅常规 / 仅追新 / 常规、追新都有。"""
    row = link_row(name)
    if not row:
        return ""
    e1 = bool(str(row.get("emby1_id") or "").strip())
    e2 = bool(str(row.get("emby2_id") or "").strip())
    if e1 and e2:
        return "常规、追新都有"
    if e1:
        return "仅常规"
    if e2:
        return "仅追新"
    return ""


def status_text(e1: bool, e2: bool) -> str:
    if e1 and e2:
        return "常规、追新都有"
    if e1:
        return "仅常规"
    if e2:
        return "仅追新"
    return "未加入 Emby"


def status_short(e1: bool, e2: bool) -> str:
    """短标签（用户端徽标用）：仅常规 / 仅追新 / 两台都有。"""
    if e1 and e2:
        return "两台都有"
    if e1:
        return "仅常规"
    if e2:
        return "仅追新"
    return "未加入"


def _fetch_users(which=1, timeout=6):
    """拉取某台 Emby 的全部用户（直连 requests，便于与旧逻辑/测试桩保持一致）；失败返回 None。"""
    host, key = raw_host_key(which)
    if not host or not key:
        return None
    try:
        st = str(cfg.get("server_type", "emby") or "emby").lower()
        base = host if st == "jellyfin" else f"{host}/emby"
        res = requests.get(f"{base}/Users", params={"api_key": key}, timeout=timeout)
        if res.status_code != 200:
            return None
        data = res.json()
        return data if isinstance(data, list) else None
    except Exception:
        return None


def _fetch_one_by_id(which, uid, timeout=5):
    if not uid:
        return None
    try:
        api = adapter_of(which)
        res = api.get(f"/Users/{uid}", timeout=timeout)
        if res.status_code == 200:
            return res.json() or None
    except Exception:
        pass
    return None


def _create_user_on(which, name: str, password=None, policy: dict = None, template_policy: dict = None,
                    enable_all_folders=True, enabled_folders=None, excluded_sub_folders=None,
                    extra_policy: dict = None, timeout=8):
    """在某台 Emby 上创建同名用户（与旧注册逻辑相同的 URL 形式，便于复用）。

    返回 (ok, user_id 或 错误信息, 状态码)。
    - 已存在同名账号时返回 (False, 'exists', 409)，由调用方决定「直接关联」。
    """
    nm = str(name or "").strip()
    if not nm:
        return False, "用户名不能为空", 400
    host, key = raw_host_key(which)
    if not host or not key:
        return False, "未配置该台 Emby 连接", 503
    try:
        # 先查是否已存在同名账号（忽略大小写），存在则直接返回 exists
        users = _fetch_users(which) or []
        for u in users:
            if _norm(u.get("Name")) == _norm(nm):
                return False, "exists", 409
    except Exception:
        pass
    try:
        res = requests.post(f"{host}/emby/Users/New?api_key={key}", json={"Name": nm}, timeout=timeout)
        if res.status_code != 200:
            return False, "用户名可能已存在", res.status_code
        new_id = str((res.json() or {}).get("Id") or "")
        if not new_id:
            return False, "创建返回异常", 500

        def _drop_partial():
            """账号已在 Emby 建出来但后续步骤失败：回滚删除，避免留下半成品/无密码账号。"""
            try:
                requests.delete(f"{host}/emby/Users/{new_id}?api_key={key}", timeout=timeout)
            except Exception:
                pass

        if password:
            pwd_res = requests.post(f"{host}/emby/Users/{new_id}/Password?api_key={key}",
                                    json={"Id": new_id, "NewPw": password}, timeout=timeout)
            if pwd_res.status_code not in (200, 204):
                _drop_partial()
                return False, "密码设置失败", pwd_res.status_code

        # 读取当前策略再合并写回，避免覆盖式接口清空权限
        try:
            p_res = requests.get(f"{host}/emby/Users/{new_id}?api_key={key}", timeout=timeout)
            policy_obj = dict((p_res.json() or {}).get("Policy", {}) or {}) if p_res.status_code == 200 else {}
            if template_policy:
                for k, v in template_policy.items():
                    if k in ("IsAdministrator", "IsDisabled", "LoginAttemptsBeforeLockout"):
                        continue
                    policy_obj[k] = v
            policy_obj["IsDisabled"] = False
            policy_obj["LoginAttemptsBeforeLockout"] = -1
            # 强制普通用户：面板/注册/自助建号创建出来的账号绝不能是管理员。
            # 某些 Emby 实例的 Users/New 默认会把新账号建成管理员（曾导致追新台
            # 全部 546 个账号 IsAdministrator=True，普通用户因此进了 Bot 管理菜单、
            # 还能用追新账号登录面板后台），这里在最终写回策略前无条件压回 False。
            policy_obj["IsAdministrator"] = False
            if policy:
                policy_obj.update(policy)
            if extra_policy:
                policy_obj.update(extra_policy)
            policy_obj["IsAdministrator"] = False
            if enabled_folders is not None:
                policy_obj["EnableAllFolders"] = bool(enable_all_folders)
                policy_obj["EnabledFolders"] = [str(x) for x in (enabled_folders or [])] if not enable_all_folders else []
            if excluded_sub_folders is not None:
                policy_obj["ExcludedSubFolders"] = list(excluded_sub_folders or [])
            requests.post(f"{host}/emby/Users/{new_id}/Policy?api_key={key}", json=policy_obj, timeout=timeout)
            return True, new_id, 200
        except Exception as e:
            _drop_partial()
            return False, str(e), 500
    except Exception as e:
        return False, str(e), 500


def _delete_user_on(which, uid, timeout=8):
    if not uid:
        return False
    host, key = raw_host_key(which)
    if not host or not key:
        return False
    try:
        res = requests.delete(f"{host}/emby/Users/{uid}?api_key={key}", timeout=timeout)
        return res.status_code in (200, 204, 404)
    except Exception:
        return False


def _apply_policy_on(which, uid, policy: dict, timeout=8):
    if not uid or not policy:
        return False
    try:
        api = adapter_of(which)
        res = api.post(f"/Users/{uid}/Policy", json=policy, timeout=timeout)
        return res.status_code in (200, 204)
    except Exception:
        return False


def _get_policy_on(which, uid, timeout=5):
    if not uid:
        return None
    try:
        api = adapter_of(which)
        res = api.get(f"/Users/{uid}", timeout=timeout)
        if res.status_code == 200:
            return (res.json() or {}).get("Policy", {}) or {}
    except Exception:
        pass
    return None


def _set_password_on(which, uid, password, timeout=8):
    if not uid or not password:
        return False
    try:
        api = adapter_of(which)
        res = api.post(f"/Users/{uid}/Password", json={"Id": uid, "NewPw": password}, timeout=timeout)
        return res.status_code in (200, 204)
    except Exception:
        return False


def _copy_avatar_on(which, uid, img_bytes, content_type="image/jpeg", timeout=8):
    """把一张图片写到某台 Emby 用户头像。

    注意：Emby 的 /Users/{id}/Images/Primary 接收的是 **Base64 文本**，
    直接发二进制会被 500 拒绝（The input is not a valid Base-64 string）。
    """
    if not uid or not img_bytes:
        return False
    try:
        import base64 as _b64
        api = adapter_of(which)
        api.delete(f"/Users/{uid}/Images/Primary", timeout=timeout)
        res = api.post(f"/Users/{uid}/Images/Primary", data=_b64.b64encode(img_bytes),
                       headers={"Content-Type": content_type}, timeout=timeout)
        return res.status_code in (200, 201, 204)
    except Exception:
        return False


# 建号串行化：查重 -> 建号 -> 写映射必须原子，否则并发注册可能两台各建出一个同名账号
NAME_LOCK = threading.Lock()


def lookup_name_exists(name: str, check_emby2: bool = True, q=None, skip_emby1: bool = False):
    """检查用户名是否已被占用（全局口径：任意一台 Emby + 面板记录）。

    返回 dict：{"exists": bool, "where": "面板"/"常规"/"追新", "emby1_id", "emby2_id",
    "unverified": [无法校验的台]}。
    规则：与任意一台 Emby 现有用户名重复，或与面板已有用户（users_meta/映射表）重复，都算已被使用。
    关键约束：某台 Emby 用户列表拉取失败时**不能当成没有重名**，记入 unverified，
    由调用方拒绝本次创建（否则上游抖动时会建出跨台同名账号）。
    """
    nm = str(name or "").strip()
    key = _norm(nm)
    _q = q or query_db
    out = {"exists": False, "where": "", "emby1_id": "", "emby2_id": "", "unverified": []}
    if not key:
        return out
    # 1) 常规 Emby
    if not skip_emby1:
        users1 = _fetch_users(1)
        if users1 is None:
            out["unverified"].append("常规")
        else:
            for u in users1:
                if _norm(u.get("Name")) == key:
                    out["exists"] = True
                    out["where"] = "常规"
                    out["emby1_id"] = str(u.get("Id") or "")
                    break
    # 2) 追新 Emby
    if check_emby2 and emby2_configured():
        users2 = _fetch_users(2)
        if users2 is None:
            out["unverified"].append("追新")
        else:
            for u in users2:
                if _norm(u.get("Name")) == key:
                    out["exists"] = True
                    if not out["where"]:
                        out["where"] = "追新"
                    out["emby2_id"] = str(u.get("Id") or "")
                    break
    # 3) 面板已有用户（映射表 + 面板主键对应的 users_meta）
    row = link_row(nm, _q)
    if row and (str(row.get("emby1_id") or "").strip() or str(row.get("emby2_id") or "").strip()):
        out["exists"] = True
        if not out["where"]:
            out["where"] = "面板已有用户"
        if not out["emby1_id"]:
            out["emby1_id"] = str(row.get("emby1_id") or "")
        if not out["emby2_id"]:
            out["emby2_id"] = str(row.get("emby2_id") or "")
    # 4) 面板里其他记录的用户名（老数据 / 仅面板存在）：users_meta.user_id、TG 绑定、求片记录
    if not out["exists"]:
        for _sql in (
            "SELECT user_id FROM users_meta WHERE LOWER(user_id) = ?",
            "SELECT user_id FROM tg_bindings WHERE LOWER(username) = ?",
            "SELECT user_id FROM request_users WHERE LOWER(username) = ?",
        ):
            try:
                _row = _q(_sql, (key,), one=True)
                if _row is not None:
                    out["exists"] = True
                    out["where"] = "面板已有用户"
                    break
            except Exception:
                continue
    return out


def name_conflict_message(taken) -> str:
    """把 lookup_name_exists 的结果翻成给用户看的拒绝原因；无冲突返回空串。

    - 任意一台 Emby 或面板已被占用 → 用户名已被使用
    - 某台 Emby 用户列表拉不到 → 无法确认是否重名，拒绝创建，避免跨台重名
    """
    if not taken:
        return ""
    if taken.get("exists"):
        return "用户名已被使用"
    bad = [str(x) for x in (taken.get("unverified") or []) if str(x).strip()]
    if bad:
        return f"暂时无法校验{'、'.join(bad)} Emby 的用户列表，请稍后重试"
    return ""


def build_register_policy(template_policy=None):
    """构造注册时的 Emby 策略（与网页注册旧逻辑保持一致）。"""
    policy = {
        "IsDisabled": False,
        "LoginAttemptsBeforeLockout": -1,
    }
    if template_policy:
        policy["EnableAllFolders"] = template_policy.get("EnableAllFolders", True)
        policy["EnabledFolders"] = template_policy.get("EnabledFolders", [])
        policy["ExcludedSubFolders"] = template_policy.get("ExcludedSubFolders", [])
        policy["EnableContentDownloading"] = template_policy.get("EnableContentDownloading", True)
        policy["EnableSyncTranscoding"] = template_policy.get("EnableSyncTranscoding", True)
        policy["EnableVideoPlaybackTranscoding"] = template_policy.get("EnableVideoPlaybackTranscoding", True)
        policy["EnablePlaybackRemuxing"] = template_policy.get("EnablePlaybackRemuxing", True)
        policy["EnableAudioPlaybackTranscoding"] = template_policy.get("EnableAudioPlaybackTranscoding", True)
        if "MaxParentalRating" in template_policy:
            policy["MaxParentalRating"] = template_policy["MaxParentalRating"]
    return policy


def primary_admin_by_name(username: str) -> bool:
    """该用户名在常规 Emby 上是否管理员。

    后台管理员身份一律以常规台为准：追新台曾出现全部普通账号被标成管理员，
    若拿追新台/任意一台的 IsAdministrator 直接判管理员，普通用户就能进管理菜单、
    甚至用追新账号登录面板后台。查不到（或常规台不可用）时按无权限处理。
    """
    nm = str(username or "").strip().lower()
    if not nm:
        return False
    try:
        from app.core import users_cache as _uc
        users, err = _uc.get_users()
        if err or not users:
            return False
        for u in users:
            if str(u.get("Name") or "").strip().lower() == nm:
                return bool((u.get("Policy") or {}).get("IsAdministrator"))
    except Exception:
        pass
    return False


def fetch_template_policy(which, template_id):
    """取模板用户策略（失败返回 None）。"""
    if not template_id:
        return None
    try:
        api = adapter_of(which)
        res = api.get(f"/Users/{template_id}", timeout=5)
        if res.status_code == 200:
            return (res.json() or {}).get("Policy", {}) or {}
    except Exception:
        pass
    return None
