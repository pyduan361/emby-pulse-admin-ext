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
            log_risk_action(uid, username, "ban", f"并发越界自动封禁（{len(sessions)}/{limit}）")
            add_sys_notification(
                notify_type="risk",
                title=f"⚡ 已自动封禁: {username}",
                message=f"并发 {len(sessions)} 超过限额 {limit}，系统已停用账号并中断播放。",
                action_url="/risk",
            )
            return {"action": "ban", "kicked": len(sessions)}
        logger.warning(f"[风控] 自动封禁 {username} 失败")
        return {"action": "ban", "kicked": 0}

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

def scan_playbacks_and_alert():
    if not cfg.get("enable_risk_control", True): return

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
            if s.get("NowPlayingItem") and s["NowPlayingItem"].get("MediaType") == "Video":
                uid = s.get("UserId")
                if not uid: continue
                if uid not in active_playbacks:
                    active_playbacks[uid] = []
                active_playbacks[uid].append(s)
                
        global _alerted_sessions
        global _last_playback_state
        
        current_alert_fingerprints = set()
        
        # 提取当前所有用户的并发数简影：{ uid: count }
        current_playback_state = {uid: len(sessions) for uid, sessions in active_playbacks.items()}
        
        # 只有在有人看，且状态与上一次不同时（有人进、出或多开），才打印雷达大盘日志
        state_changed = current_playback_state != _last_playback_state
        
        if len(active_playbacks) > 0 and state_changed:
            logger.info(f"📡 [天眼雷达] 播放并发状态发生更新... 当前有 {len(active_playbacks)} 名用户在看视频。")

        for uid, user_sessions in active_playbacks.items():
            limit = get_user_concurrent_limit(uid)
            current_count = len(user_sessions)
            username = user_sessions[0].get("UserName", "未知用户")
            
            # 🔥 重点拦截：只有当具体的这个用户并发数变化了，才打印它的日志
            if current_count != _last_playback_state.get(uid, 0):
                logger.info(f"   ▶️ 锁定用户: {username} | 当前并发: {current_count} | 专属限额: {limit}")
            
            if current_count > limit:
                devices_info = []
                alert_trigger_ids = []
                for s in user_sessions:
                    dev_name = s.get("DeviceName", "未知设备")
                    client = s.get("Client", "未知客户端")
                    sid = s.get("Id", "")
                    devices_info.append(f"{dev_name} ({client})")
                    alert_trigger_ids.append(sid)
                
                fingerprint = f"{uid}-" + "-".join(sorted(alert_trigger_ids))
                current_alert_fingerprints.add(fingerprint)
                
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
                    # ⚡ 告警之后按配置自动处置，off 时等于原版行为
                    try:
                        auto_enforce(uid, username, user_sessions, limit)
                    except Exception as e:
                        logger.error(f"[风控] 自动处置异常: {e}")
                else:
                    if state_changed:
                        logger.info(f"⚠️ [风控防抖] {username} 的这批设备已在处置中，忽略重复报警...")
                    
        # 更新记忆体状态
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
    # 稍微延迟等 Emby session 注册完成再扫描
    def delay_scan():
        time.sleep(3)
        scan_playbacks_and_alert()
    threading.Thread(target=delay_scan, daemon=True).start()

def _risk_monitor_loop():
    while True:
        try: scan_playbacks_and_alert()
        except: pass
        time.sleep(60) 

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
    logger.info("👁️ [风险管控] 零延迟天眼系统已启动 (事件驱动 + 60s兜底)")