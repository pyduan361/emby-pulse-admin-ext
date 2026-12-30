"""求片自动入库识别。

管理员点「接单」后，工单状态是「已接单，正在上片」(4) 或「已通过，等待下载」(1)。
如果片源已经进了 Emby 片库、但管理员忘了点「已上片完成」，这里会定时比对两台
Emby 的片库：命中即复用 change_request_status 把工单推进到「已入库」(2)，
走同一套用户通知 / 管理员卡片同步 / 审计，全程幂等，不重复打扰用户。
"""

import logging
import threading
import time

from app.core.config import cfg
from app.core.database import query_db
from app.services import bot_user as BU

# 项目日志统一走 uvicorn logger（root 未配置 handler，用 __name__ 会静默丢日志）
logger = logging.getLogger("uvicorn")

_STARTED = [False]
_START_LOCK = threading.Lock()
_SCAN_LOCK = threading.Lock()
_LAST_SCAN_AT = [0.0]


def enabled() -> bool:
    """自动入库总开关（默认开）。"""
    raw = cfg.get("request_auto_arrive", True)
    if isinstance(raw, bool):
        return raw
    return str(raw).strip().lower() not in ("0", "false", "off", "no", "")


def _interval() -> float:
    try:
        return max(30.0, float(cfg.get("request_auto_arrive_interval", 180) or 180))
    except Exception:
        return 180.0


def _delay() -> int:
    """接单后至少等待多少秒才判入库：避免刚点接单、片库原有同名片立刻被判完成。"""
    try:
        return max(0, int(cfg.get("request_auto_arrive_delay", 120) or 0))
    except Exception:
        return 120


def _target_whichs():
    """需要比对的 Emby 实例：常规台，追新台若已配置也算。"""
    ws = [1]
    try:
        from app.core import emby_multi as em
        if em.emby2_configured():
            ws.append(2)
    except Exception:
        pass
    return ws


def _candidate_rows(delay=None, limit: int = 50):
    """所有还没入库、且已过最短等待时间的工单（状态 1 已推送待下载 / 4 已接单）。"""
    d = _delay() if delay is None else max(0, int(delay))
    try:
        rows = query_db(
            "SELECT tmdb_id, title, year, media_type, season, status FROM media_requests "
            "WHERE status IN (1, 4) AND ("
            "  COALESCE(updated_at, created_at) IS NULL "
            "  OR datetime(COALESCE(updated_at, created_at)) <= datetime('now', ?)"
            ") ORDER BY datetime(COALESCE(updated_at, created_at)) ASC LIMIT ?",
            (f"-{d} seconds", int(limit)),
        ) or []
    except Exception as e:
        logger.warning(f"[求片自动入库] 读取待入库工单失败: {e}")
        return []
    out = []
    for r in rows:
        try:
            out.append({
                "tmdb_id": r["tmdb_id"], "title": r["title"], "year": r["year"],
                "media_type": r["media_type"], "season": r["season"], "status": r["status"],
            })
        except Exception:
            try:
                out.append(dict(r))
            except Exception:
                continue
    return out


def _library_hit(tid, season, media_type, title, year):
    """依次查各台 Emby 片库，返回 (hit, which)。"""
    from app.routers import media_request as MR
    for w in _target_whichs():
        try:
            hit = MR._library_hit_on(w, tid, media_type or "movie", season or 0,
                                     title or "", year or "")
        except Exception as e:
            logger.warning(f"[求片自动入库] 片库比对失败 which={w} tmdb={tid} s={season}: {e}")
            hit = {}
        if hit:
            return hit, w
    return {}, 0


def _scan_once(bot=None, limit: int = 50, delay=None) -> dict:
    """扫一轮待入库工单：片库命中就自动推进到已入库。"""
    if not _SCAN_LOCK.acquire(blocking=False):
        return {"checked": 0, "arrived": 0, "failed": 0}
    try:
        rows = _candidate_rows(delay=delay, limit=limit)
        checked = arrived = failed = 0
        for r in rows:
            try:
                tid = int(r["tmdb_id"])
                sea = int(r["season"] or 0)
            except (TypeError, ValueError):
                continue
            checked += 1
            hit, which = _library_hit(tid, sea, r.get("media_type"), r.get("title"), r.get("year"))
            if not hit:
                continue
            try:
                res = BU.change_request_status(tid, sea, 2, source="auto_arrive", bot=bot)
            except Exception as e:
                failed += 1
                logger.warning(f"[求片自动入库] 状态更新异常 tmdb={tid} s={sea}: {e}")
                continue
            if res.get("ok") and res.get("changed"):
                arrived += 1
                name = str(r.get("title") or "")
                if sea:
                    name += f" 第{sea}季"
                logger.info(
                    f"[求片自动入库] 《{name}》tmdb={tid} s={sea} 已在片库命中"
                    f"（{'常规' if which == 1 else '追新'}台：{hit.get('name') or ''}），自动标记为已入库")
                try:
                    from app.services import admin_ops
                    admin_ops.audit("求片自动入库", f"tmdb={tid} s={sea}",
                                    f"片库已存在（{'常规' if which == 1 else '追新'}台），自动标记已入库",
                                    source="auto")
                except Exception:
                    pass
            elif not res.get("ok") and not res.get("policy_blocked"):
                failed += 1
                logger.warning(f"[求片自动入库] 更新失败 tmdb={tid} s={sea}: {res.get('error')}")
        if arrived or failed:
            logger.info(f"[求片自动入库] 检查 {checked} 条，自动入库 {arrived}，失败 {failed}")
        return {"checked": checked, "arrived": arrived, "failed": failed}
    finally:
        _SCAN_LOCK.release()


def scan_if_due(bot=None, min_gap: float = 25.0, limit: int = 20):
    """管理端打开求片面板时顺手触发一次（节流），返回扫描结果；未到期返回 None。"""
    if not enabled():
        return None
    now = time.time()
    if now - _LAST_SCAN_AT[0] < max(0.0, float(min_gap)):
        return None
    _LAST_SCAN_AT[0] = now
    try:
        return _scan_once(bot=bot, limit=limit)
    except Exception as e:
        logger.warning(f"[求片自动入库] 手动触发扫描异常: {e}")
        return None


def kick_async(bot=None, min_gap: float = 25.0) -> None:
    """异步触发一次（不阻塞调用方）。"""
    if not enabled():
        return
    if time.time() - _LAST_SCAN_AT[0] < max(0.0, float(min_gap)):
        return
    _LAST_SCAN_AT[0] = time.time()
    threading.Thread(target=lambda: _safe_scan(bot), daemon=True, name="req-auto-arrive-kick").start()


def _safe_scan(bot=None):
    try:
        _scan_once(bot=bot, limit=20)
    except Exception as e:
        logger.warning(f"[求片自动入库] 异步扫描异常: {e}")


def _loop(bot=None):
    # 启动后先等一小会儿，避开应用启动瞬间的预热高峰
    time.sleep(15)
    while True:
        try:
            if enabled():
                _scan_once(bot=bot)
        except Exception as e:
            logger.warning(f"[求片自动入库] 巡检异常: {e}")
        time.sleep(_interval())


def start_worker(bot=None):
    """启动后台线程（幂等）。"""
    if _STARTED[0]:
        return
    with _START_LOCK:
        if _STARTED[0]:
            return
        _STARTED[0] = True
    threading.Thread(target=_loop, args=(bot,), daemon=True, name="req-auto-arrive").start()
    logger.info("[求片自动入库] 后台巡检线程已启动（接单后定时比对片库，命中自动标记已入库）")
