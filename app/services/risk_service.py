import sqlite3
import requests
import logging
import time
import threading
from app.core.config import cfg, DB_PATH
from app.core.database import add_sys_notification
from app.core.event_bus import bus
from app.core.upstream import resilient_get

logger = logging.getLogger("uvicorn")

# ==========================================
# 🗡️ 屠龙刀：强力执法接口
# ==========================================
def _server_creds(which: int = 1):
    """取某台 Emby 的 (host, api_key)；2 = 追新。"""
    if int(which or 1) == 2:
        return (cfg.get("emby2_host", "") or "").rstrip('/'), cfg.get("emby2_api_key", "") or ""
    return (cfg.get("emby_host", "") or "").rstrip('/'), cfg.get("emby_api_key", "") or ""


def kick_session(session_id: str, reason: str = "管理员强制中止播放", which: int = 1):
    host, api_key = _server_creds(which)
    if not host or not api_key: return False
    
    url = f"{host}/emby/Sessions/{session_id}/Playing/Stop"
    try:
        res = requests.post(url, headers={"X-Emby-Token": api_key}, timeout=5)
        return res.status_code in [200, 204]
    except Exception as e:
        logger.error(f"[风控] 踢出设备失败: {e}")
        return False

def ban_user(user_id: str):
    """风控封禁：锁内读最新全量 Policy、只改 IsDisabled 再整份回写。

    旧实现直接 GET 后整份 POST，与面板/守护线程并发时会互相覆盖；这里统一走
    policy_io，保证只停用账号、不清空其它权限，也不把别人的并发修改盖回去。

    两台合并口径：传入规范主键（或任意一台 raw uid）时，同账号在常规 / 追新
    两台 Emby 上的账号都要停用，避免只封了一台、另一台照常登录。
    """
    try:
        from app.core import policy_io as _pio
        from app.services import shared_stats as _ss
        targets = _ss.account_targets(user_id, db_path=DB_PATH) or [(1, str(user_id))]
        ok_any = False
        for which, raw in targets:
            ok, err, _p = _pio.set_disabled(which, raw, True, timeout=5)
            if ok:
                ok_any = True
            else:
                logger.error(f"[风控] 封禁用户失败({err})")
        return ok_any
    except Exception as e:
        logger.error(f"[风控] 封禁用户失败: {e}")
        return False

def log_risk_action(user_id: str, username: str, action: str, reason: str):
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.cursor()
        cur.execute("INSERT INTO risk_logs (user_id, username, action, reason) VALUES (?, ?, ?, ?)", (user_id, username, action, reason))
        if action == "ban":
            # 风险等级跟着账号走：同账号另一台的行也一起标记
            uids = {user_id}
            try:
                from app.services import shared_stats as _ss
                uids.update(raw for _w, raw in _ss.account_targets(user_id, db_path=DB_PATH))
            except Exception:
                pass
            for u in uids:
                cur.execute("UPDATE users_meta SET risk_level = 'banned' WHERE user_id = ?", (u,))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"[风控] 记录日志失败: {e}")

# ==========================================
# ⚡ 自动处置：并发越界不再只是告警
# ==========================================
def _parse_ts(s):
    """Emby 的 LastActivityDate 是 2026-12-09T03:48:47.0000000Z 这种格式。"""
    if not s:
        return 0
    try:
        t = str(s).replace("Z", "")
        t = t.split(".")[0]
        return time.mktime(time.strptime(t, "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0


def auto_enforce(uid: str, username: str, sessions: list, limit: int) -> dict:
    """按配置自动处置越界行为。

    risk_auto_action:
      off  - 只告警（默认，等于原版行为）
      kick - 保留最早的 limit 路，踢掉后来居上的
      ban  - 直接停用账号并踢下线

    返回 {"action": ..., "kicked": n} 便于上层提示。
    """
    action = str(cfg.get("risk_auto_action", "off") or "off").lower()
    if action not in ("kick", "ban"):
        return {"action": "off", "kicked": 0}

    if action == "ban":
        if ban_user(uid):
            # 停用账号后再逐个踢掉正在播放的会话，确保「立即中断」，
            # 并如实统计真正踢成功的路数（不再虚报 len(sessions)）。
            kicked = 0
            for s in sessions:
                if kick_session(s.get("Id", ""), f"并发越界自动封禁（{len(sessions)}/{limit}）"):
                    kicked += 1
            log_risk_action(uid, username, "ban", f"并发越界自动封禁（{len(sessions)}/{limit}，中断{kicked}路）")
            add_sys_notification(
                notify_type="risk",
                title=f"⚡ 已自动封禁: {username}",
                message=f"并发 {len(sessions)} 超过限额 {limit}，系统已停用账号并中断 {kicked} 路播放。",
                action_url="/risk",
            )
            return {"action": "ban", "kicked": kicked, "success": True}
        logger.warning(f"[风控] 自动封禁 {username} 失败")
        return {"action": "ban", "kicked": 0, "success": False}

    # kick：按最后活动时间升序，保留最早的 limit 路，其余踢掉
    ordered = sorted(sessions, key=lambda s: _parse_ts(s.get("LastActivityDate")))
    victims = ordered[limit:]
    kicked = 0
    for s in victims:
        if kick_session(s.get("Id", ""), f"并发越界自动中断（限额 {limit}）"):
            kicked += 1

    if kicked:
        log_risk_action(uid, username, "kick", f"并发越界自动中断 {kicked} 路（{len(sessions)}/{limit}）")
        add_sys_notification(
            notify_type="risk",
            title=f"⚡ 已自动中断: {username}",
            message=f"并发 {len(sessions)} 超过限额 {limit}，系统保留了 {limit} 路，中断 {kicked} 路。",
            action_url="/risk",
        )
    return {"action": "kick", "kicked": kicked}


# ==========================================
# 🎭 共享号自动处置：同时播放设备 > 2 台且持续 10 分钟
# ==========================================
# 旧口径是「同一分钟 >= N 个不同 IP」，它会误伤手机切 Wi-Fi/蜂窝、家庭宽带
# NAT 下同户多人，也不能反映「真的同时在播」。改为按播放行为判定：
#   同一账号，同一分钟里「正在播放（有内容且未暂停）」的不同设备数 > 2 台，
#   并且这种状态连续保持满 shared_min_minutes 分钟，才判定为共享号并踢下线。
# 计数单位仍然是分钟快照（session_snap），不认请求数。
_shared_lock = threading.Lock()
_shared_handled: dict = {}          # uid -> (last_ts, last_ok)
_SHARED_BAN_TTL = 3600.0            # 封禁成功后同一账号 1 小时内不重复封/刷日志
_SHARED_KICK_TTL = 600.0            # 踢出后 10 分钟内不重复处置
_SHARED_FAIL_TTL = 300.0            # 处置失败 5 分钟后重试


def _shared_candidates(minutes: int = 30, min_devs: int = 3,
                       min_minutes: int = 10) -> list:
    """找出「同时播放设备 > min_devs-1 台、连续保持 >= min_minutes 分钟」的账号。

    口径（两台 Emby 合并统计）：
      · 同一面板账号在两台 Emby 上的原始账号按 emby_user_links 归并到规范主键；
      · 只看正在播放：item_id 非空且 paused=0（暂停、挂着浏览都不算）；
      · 同一分钟的设备数 = 两台全部会话的 device_id 并集，按 device_id 去重：
        同一设备残留多条会话、或同一设备两台同时在线都只算一路；
      · 同一分钟设备数 >= min_devs 记为一个「超限分钟」；
      · 只有连续的超限分钟数达到 min_minutes 才算共享号（中间断 1 分钟即重新计数，
        避免只是短暂多设备切换被误判）。
    返回按 (连续分钟数, 设备数) 倒序，最多 100 个。
    """
    from app.services import shared_stats as _ss
    rows = _ss.analyze(minutes=minutes, min_devs=min_devs, min_minutes=min_minutes,
                       db_path=DB_PATH, limit=100)
    out = [{
        "user_id": r["user_id"], "username": r["username"],
        "devs": r["max_devs"], "minutes_run": r["run_minutes"],
        "minute": r["last_hot"], "first_minute": r["first_hot"],
        "servers": r.get("servers", []),
    } for r in rows]
    return out[:100]


def _kick_user_all_sessions(uid: str, reason: str, offline: bool = False) -> int:
    """停掉指定账号当前所有会话（共享号处置用）。

    两台合并口径：同一面板账号在常规 / 追新两台上的账号一起处置——逐台拉
    /Sessions，按该台对应的 raw UserId 匹配后停播；offline=True 时同时注销
    会话（真正踢下线，需重新登录），不改设备授权、不封号。
    """
    try:
        from app.services import shared_stats as _ss
        targets = _ss.account_targets(uid, db_path=DB_PATH) or [(1, str(uid))]
    except Exception:
        targets = [(1, str(uid))]
    by_which = {}
    for which, raw in targets:
        by_which.setdefault(int(which), set()).add(str(raw))

    kicked = 0
    for which, uids in sorted(by_which.items()):
        host, api_key = _server_creds(which)
        if not host or not api_key:
            continue
        sessions = []
        try:
            res = resilient_get(f"{host}/emby/Sessions",
                                headers={"X-Emby-Token": api_key},
                                timeout=(3.5, 12), retries=1, key=f"risk-kick-{which}")
            if res is not None and res.status_code == 200:
                sessions = res.json() or []
        except Exception as e:
            logger.warning(f"[风控] 共享号踢出读取会话失败(台{which}): {e}")
        for s in sessions:
            suid = str(s.get("UserId") or "")
            if suid not in uids:
                continue
            sid = s.get("Id", "")
            if kick_session(sid, reason, which=which):
                kicked += 1
            if offline and sid:
                # 注销会话 = 踢下线：客户端连接断开，需重新登录
                try:
                    r = requests.post(f"{host}/emby/Sessions/{sid}/Users/{suid}/Delete",
                                      headers={"X-Emby-Token": api_key}, timeout=8)
                    if r.status_code in (200, 204):
                        kicked += 0          # 已计入上面的 kick，这里只做下线
                except Exception as e:
                    logger.warning(f"[风控] 共享号注销会话失败(台{which}) {sid}: {e}")
    return kicked


def auto_enforce_shared(uid: str, username: str, devs: int, minutes_run: int,
                        minute: str, action: str) -> dict:
    """按配置处置共享号（同时播放设备超限且持续够久）。返回 {"action","kicked","success"}。"""
    action = str(action or "off").lower()
    if action not in ("kick", "ban"):
        return {"action": "off", "kicked": 0, "success": False}
    detail = f"同时 {devs} 台设备播放并持续 {minutes_run} 分钟（截至 {minute}）"
    if action == "ban":
        if not ban_user(uid):
            logger.warning(f"[风控] 共享号自动封禁 {username} 失败")
            return {"action": "ban", "kicked": 0, "success": False}
        kicked = _kick_user_all_sessions(uid, f"共享号多设备自动封禁（{detail}）", offline=True)
        log_risk_action(uid, username, "ban", f"共享号多设备自动封禁：{detail}，中断 {kicked} 路")
        add_sys_notification(
            notify_type="risk",
            title=f"⚡ 已自动封禁共享号: {username}",
            message=f"{detail}，系统已停用账号并踢下线 {kicked} 路播放。",
            action_url="/risk",
        )
        return {"action": "ban", "kicked": kicked, "success": True}

    kicked = _kick_user_all_sessions(uid, f"共享号多设备自动踢下线（{detail}）", offline=True)
    if kicked:
        log_risk_action(uid, username, "kick", f"共享号多设备踢下线 {kicked} 路：{detail}")
        add_sys_notification(
            notify_type="risk",
            title=f"⚡ 已踢下线共享号: {username}",
            message=f"{detail}，系统已中断 {kicked} 路播放并踢下线，可重新登录。",
            action_url="/risk",
        )
    return {"action": "kick", "kicked": kicked, "success": kicked > 0}


def scan_shared_accounts() -> int:
    """按共享号口径（同时播放设备 > 2 台且持续 >= 10 分钟）扫描并处置。"""
    if not cfg.get("enable_risk_control", True):
        return 0
    action = str(cfg.get("shared_auto_action", "kick") or "kick").lower()
    if action not in ("kick", "ban"):
        return 0
    try:
        min_devs = int(cfg.get("shared_min_devs", 3) or 3)
    except Exception:
        min_devs = 3
    min_devs = max(2, min(min_devs, 10))
    try:
        min_minutes = int(cfg.get("shared_min_minutes", 10) or 10)
    except Exception:
        min_minutes = 10
    min_minutes = max(1, min(min_minutes, 180))
    if not _shared_lock.acquire(False):
        return 0
    n = 0
    try:
        now = time.time()
        # 窗口留足余量：要凑够连续 min_minutes 分钟，扫描窗口取 2 倍上限
        window = max(15, min_minutes * 2)
        for c in _shared_candidates(minutes=window, min_devs=min_devs,
                                    min_minutes=min_minutes):
            uid = c["user_id"]
            last = _shared_handled.get(uid)
            if last:
                last_ts, last_ok = last
                ttl = _SHARED_BAN_TTL if (last_ok and action == "ban") else (
                    _SHARED_KICK_TTL if last_ok else _SHARED_FAIL_TTL)
                if now - last_ts < ttl:
                    continue
            try:
                res = auto_enforce_shared(uid, c["username"], c["devs"],
                                          c["minutes_run"], c["minute"], action)
                ok = bool(res.get("success"))
                _shared_handled[uid] = (now, ok)
                if ok:
                    n += 1
                logger.info(f"[风控] 共享号处置 {c['username']} action={action} "
                            f"devs={c['devs']} run={c['minutes_run']}min "
                            f"ok={ok} kicked={res.get('kicked', 0)}")
            except Exception as e:
                _shared_handled[uid] = (now, False)
                logger.error(f"[风控] 共享号处置异常 {c.get('username')}: {e}")
        # 清理过期记忆，避免常驻进程累积
        if len(_shared_handled) > 500:
            for k in [k for k, v in _shared_handled.items() if now - v[0] > _SHARED_BAN_TTL]:
                _shared_handled.pop(k, None)
        return n
    finally:
        _shared_lock.release()


# ==========================================
# 👁️ 天眼：零延迟实时扫描
# ==========================================
def get_user_concurrent_limit(user_id: str) -> int:
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.cursor()
        cur.execute("SELECT max_concurrent FROM users_meta WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        conn.close()
        if row and row[0] is not None: return int(row[0]) 
    except: pass
    return int(cfg.get("default_max_concurrent", 2))

_alerted_sessions = set()
# 🔥 核心更新：状态记忆体，用于记录上一次扫描的并发情况，防刷屏
_last_playback_state = {}
_last_err_log = [0.0]
# 防止事件线程与兜底线程并发扫描造成重复处置/重复封禁
_scan_lock = threading.Lock()


def _is_paused(session: dict) -> bool:
    """暂停中的播放不应计入「同时播放」并发数。"""
    try:
        return bool((session.get("PlayState") or {}).get("IsPaused"))
    except Exception:
        return False


def _dedupe_sessions(sessions: list) -> list:
    """按 DeviceId 去重：同一设备残留的多条会话只算一路；
    没有 DeviceId 的回退到 session Id，仍没有的按对象身份保留。"""
    seen = set()
    out = []
    for s in sessions:
        key = s.get("DeviceId") or s.get("Id") or id(s)
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
    return out

def scan_playbacks_and_alert():
    if not cfg.get("enable_risk_control", True): return

    # 非阻塞锁：事件线程与 60s 兜底线程可能同时进入，拿不到锁就跳过本轮，
    # 避免同一批超限会话被重复告警/重复封禁。
    if not _scan_lock.acquire(False):
        return
    try:
        _scan_once()
    finally:
        _scan_lock.release()


def _scan_once():
    """并发口径统一交给 playback_guard：同一面板账号的常规 + 追新两个 Emby
    账号合计计数，共享一个同时播放上限；超限时踢出全部设备 + 暂停 + 提示。

    不再按单个 raw_uid 各自限额（旧口径会出现 2+2=4），也不再因并发越界封号。
    """
    try:
        from app.services import playback_guard as _pg
        _pg.scan_and_enforce()
    except Exception as e:
        now = time.time()
        if now - _last_err_log[0] >= 300:
            _last_err_log[0] = now
            logger.error(f"[风控天眼] 扫描异常: {type(e).__name__}: {e}")

def _on_playback_start(data):
    # 播放并发守卫已在 webhook 路由内同步完成「启动前校验/超限处置」，
    # 这里不再为每个 playback.start 额外触发全量 /Sessions 扫描（避免重复拉取）；
    # 漏事件/超限状态的兜底由 playback_guard 的 5 秒周期扫描负责。
    return

def _risk_monitor_loop():
    while True:
        try: scan_playbacks_and_alert()
        except: pass
        try: scan_shared_accounts()
        except: pass
        time.sleep(30)   # 兜底周期由 60s 缩短到 30s

def _on_risk_alert_for_web(data):
    username = data.get("username", "未知")
    current = data.get("current", 0)
    limit = data.get("limit", 0)
    
    add_sys_notification(
        notify_type="risk",
        title=f"🚨 账号并发越界: {username}",
        message=f"当前并发 {current} / 额度 {limit}，请立即处理！",
        action_url="/risk"
    )

def start_risk_monitor():
    bus.subscribe("notify.playback.start", _on_playback_start)
    bus.subscribe("notify.risk.alert", _on_risk_alert_for_web)
    
    threading.Thread(target=_risk_monitor_loop, daemon=True, name="RiskMonitorThread").start()
    logger.info("👁️ [风险管控] 零延迟天眼系统已启动 (事件驱动 + 30s兜底)")