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
def kick_session(session_id: str, reason: str = "管理员强制中止播放"):
    host = cfg.get("emby_host", "").rstrip('/')
    api_key = cfg.get("emby_api_key", "")
    if not host or not api_key: return False
    
    url = f"{host}/emby/Sessions/{session_id}/Playing/Stop"
    try:
        res = requests.post(url, headers={"X-Emby-Token": api_key}, timeout=5)
        return res.status_code in [200, 204]
    except Exception as e:
        logger.error(f"[风控] 踢出设备失败: {e}")
        return False

def ban_user(user_id: str):
    host = cfg.get("emby_host", "").rstrip('/')
    api_key = cfg.get("emby_api_key", "")
    if not host or not api_key: return False
    
    policy_url = f"{host}/emby/Users/{user_id}"
    try:
        res = requests.get(policy_url, headers={"X-Emby-Token": api_key}, timeout=5)
        if res.status_code == 200:
            user_data = res.json()
            policy = user_data.get("Policy", {})
            policy["IsDisabled"] = True
            
            update_url = f"{host}/emby/Users/{user_id}/Policy"
            update_res = requests.post(update_url, headers={"X-Emby-Token": api_key}, json=policy, timeout=5)
            return update_res.status_code in [200, 204]
    except Exception as e:
        logger.error(f"[风控] 封禁用户失败: {e}")
    return False

def log_risk_action(user_id: str, username: str, action: str, reason: str):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute("INSERT INTO risk_logs (user_id, username, action, reason) VALUES (?, ?, ?, ?)", (user_id, username, action, reason))
        if action == "ban":
            cur.execute("UPDATE users_meta SET risk_level = 'banned' WHERE user_id = ?", (user_id,))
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
# 👁️ 天眼：零延迟实时扫描
# ==========================================
def get_user_concurrent_limit(user_id: str) -> int:
    try:
        conn = sqlite3.connect(DB_PATH)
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
    host = cfg.get("emby_host", "").rstrip('/')
    api_key = cfg.get("emby_api_key", "")
    if not host or not api_key: return

    try:
        # 上游抖动时这里返回 None（内部已重试+熔断+日志限流），本轮按空数据跳过。
        res = resilient_get(f"{host}/emby/Sessions",
                            headers={"X-Emby-Token": api_key},
                            timeout=(3.5, 5.5), retries=1, key="risk-sessions")
        if res is None or res.status_code != 200: return
        sessions = res.json()

        active_playbacks = {}
        for s in sessions:
            item = s.get("NowPlayingItem") or {}
            if not item or item.get("MediaType") != "Video": continue
            if _is_paused(s): continue          # 暂停不计入并发
            uid = s.get("UserId")
            if not uid: continue
            active_playbacks.setdefault(uid, []).append(s)

        # 按设备去重：同账号同一设备残留多条会话只算一路
        for uid in active_playbacks:
            active_playbacks[uid] = _dedupe_sessions(active_playbacks[uid])

        global _alerted_sessions
        global _last_playback_state

        current_alert_fingerprints = set()
        current_playback_state = {uid: len(ss) for uid, ss in active_playbacks.items()}
        state_changed = current_playback_state != _last_playback_state

        if active_playbacks and state_changed:
            logger.info(f"📡 [天眼雷达] 播放并发状态发生更新... 当前有 {len(active_playbacks)} 名用户在看视频。")

        for uid, user_sessions in active_playbacks.items():
            limit = get_user_concurrent_limit(uid)
            current_count = len(user_sessions)
            username = user_sessions[0].get("UserName", "未知用户")

            if current_count != _last_playback_state.get(uid, 0):
                logger.info(f"   ▶️ 锁定用户: {username} | 当前并发: {current_count} | 专属限额: {limit}")

            # 只有严格超过限额才触发（等于限额是允许的）
            if current_count > limit:
                devices_info = []
                alert_trigger_ids = []
                for s in user_sessions:
                    dev_name = s.get("DeviceName", "未知设备")
                    client = s.get("Client", "未知客户端")
                    devices_info.append(f"{dev_name} ({client})")
                    alert_trigger_ids.append(s.get("Id", ""))

                fingerprint = f"{uid}-" + "-".join(sorted(alert_trigger_ids))

                if fingerprint not in _alerted_sessions:
                    log_risk_action(uid, username, "warn", f"并发超限: 当前 {current_count} / 限额 {limit}")
                    devices_text = "\n".join([f"  🔸 {d}" for d in devices_info])
                    logger.warning(f"🚨 [风控执行] 发现越界！立即通过总线呼叫机器人发送警报！")

                    bus.publish("notify.risk.alert", {
                        "user_id": uid,
                        "username": username,
                        "current": current_count,
                        "limit": limit,
                        "devices_info": devices_text
                    })
                    # ⚡ 告警之后按配置自动处置：off 只告警；ban/kick 才动手。
                    # 只有处置「成功」才写入去重集；失败则下一轮重试，避免一次网络抖动
                    # 让这批会话被永久放行。
                    handled = False
                    try:
                        result = auto_enforce(uid, username, user_sessions, limit)
                        action = (result or {}).get("action")
                        if action in (None, "off"):
                            handled = True  # 只告警模式，无需重试处置
                        elif action == "ban":
                            handled = bool((result or {}).get("success"))
                        elif action == "kick":
                            handled = (result or {}).get("kicked", 0) > 0
                    except Exception as e:
                        logger.error(f"[风控] 自动处置异常: {e}")
                    if handled:
                        current_alert_fingerprints.add(fingerprint)
                    else:
                        logger.warning(f"[风控] {username} 处置未成功，保留指纹以便下轮重试")
                else:
                    if state_changed:
                        logger.info(f"⚠️ [风控防抖] {username} 的这批设备已在处置中，忽略重复报警...")

        # 更新记忆体状态：只保留已成功处置的指纹
        _alerted_sessions.clear()
        _alerted_sessions.update(current_alert_fingerprints)
        _last_playback_state = current_playback_state

    except Exception as e:
        # 网络类错误已经在 resilient_get 里限流记过；到这里的是解析/业务异常，
        # 同样 5 分钟最多记一条，避免一个坏数据把日志刷满。
        now = time.time()
        if now - _last_err_log[0] >= 300:
            _last_err_log[0] = now
            logger.error(f"[风控天眼] 扫描异常: {type(e).__name__}: {e}")

def _on_playback_start(data):
    # 立即扫描一次（尽早拦截），再短延迟复核一次（等 Emby session 完全注册/并发成军）。
    # 多个 playbackstart 事件会各起一个线程，由 scan 内的非阻塞锁保证不会重复处置。
    def quick_scan():
        scan_playbacks_and_alert()
        time.sleep(1.5)
        scan_playbacks_and_alert()
    threading.Thread(target=quick_scan, daemon=True).start()

def _risk_monitor_loop():
    while True:
        try: scan_playbacks_and_alert()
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