"""上游 ``/Users`` 的统一缓存（stale-while-revalidate）。

一次 ``/Users`` 约 1.7MB、耗时 1.9s，而面板里至少三处要用：
用户管理页（要完整对象树，含 Policy）、播放报表（要 Id → Name 与管理员 Id）、
以及若干「这个 uid 是谁」的旁路。以前每处各存一份短 TTL 缓存，
同一份大响应被反复拉取 —— 播放报表冷启动 4.2s 里有 1.9s 就花在这上面。

这里收拢成一份：
- TTL（默认 60s）内直接命中，不发请求；
- 过期后**先返回旧值**，只让一个后台线程去刷新（stale-while-revalidate），
  请求线程不再为这 1.9s 买单；
- 旧值最长可用到 ``STALE_MAX``（10 分钟），上游抖动时页面不至于整块报错；
- 刷新失败后有最小重试间隔，避免上游抖的时候被反复撞。
"""
import logging
import threading
import time

from app.core.media_adapter import media_api

logger = logging.getLogger("uvicorn")

TTL = 90.0
# 旧值最长可用 1 小时：常规台 /Users 偶尔要 20~100s 才回（弱机+带宽抖动），
# 若超时后同步重拉会把 bot 命令拖到 6s 超时；宁可先用旧值、后台慢慢刷新。
STALE_MAX = 3600.0
MIN_RETRY = 15.0
# 后台拉取超时放宽：常规台 1.7MB 平时 2~7s，但拥堵时实测 40~60s；
# 25s 太短会让后台刷新次次失败、缓存永远停在旧值甚至一直是空的（首访卡 10s）。
FETCH_TIMEOUT = 75.0

_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()

_DATA = None      # list[dict] | None
_TS = 0.0
_ERR = ""
_REFRESHING = False
_NEXT_TRY = 0.0
_LAST_ERR_LOG = 0.0


# ===== 多 Emby：追新 /Users 独立缓存（单台未配置时不启用）=====
_DATA2 = None
_TS2 = 0.0
_ERR2 = ""
_REFRESHING2 = False
_NEXT_TRY2 = 0.0
_LAST_ERR_LOG2 = 0.0
_REFRESH_LOCK2 = threading.Lock()


def _fetch(timeout=FETCH_TIMEOUT):
    """真正打一次上游。成功返回 (list, None)，失败返回 (None, err)。"""
    try:
        res = media_api.get("/Users", timeout=timeout)
        if res.status_code != 200:
            return None, "HTTP %s" % res.status_code
        data = res.json()
        if not isinstance(data, list):
            return None, "响应格式异常"
        return data, None
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:120] or "no message")


def _fetch2(timeout=FETCH_TIMEOUT):
    """追新 Emby 的 /Users。成功返回 (list, None)，失败返回 (None, err)。"""
    try:
        from app.core.config import cfg
        if not (cfg.get("emby2_host") or "").strip() or not (cfg.get("emby2_api_key") or "").strip():
            return None, "未配置追新"
        from app.core.media_adapter import media_api2
        res = media_api2.get("/Users", timeout=timeout)
        if res.status_code != 200:
            return None, "HTTP %s" % res.status_code
        data = res.json()
        if not isinstance(data, list):
            return None, "响应格式异常"
        return data, None
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:120] or "no message")


def _log_err2(err):
    global _LAST_ERR_LOG2
    now = time.time()
    with _LOCK:
        if now - _LAST_ERR_LOG2 < 300:
            return
        _LAST_ERR_LOG2 = now
    logger.warning("[用户缓存] 追新 Emby /Users 不可用: %s；5 分钟内不再重复记录", err)


def _refresh_now2(seen_ts=0.0, timeout=FETCH_TIMEOUT, wait_lock=True):
    global _DATA2, _TS2, _ERR2, _NEXT_TRY2
    if wait_lock:
        _REFRESH_LOCK2.acquire()
    elif not _REFRESH_LOCK2.acquire(False):
        return False, ""
    try:
        with _LOCK:
            if _DATA2 is not None and _TS2 > seen_ts:
                return True, ""
            if time.time() < _NEXT_TRY2:
                return False, _ERR2 or "上游暂不可用"
        data, err = _fetch2(timeout)
        with _LOCK:
            if data is not None:
                _DATA2, _TS2, _ERR2 = data, time.time(), ""
                return True, ""
            _ERR2 = err or "媒体服务器无法连接"
            _NEXT_TRY2 = time.time() + MIN_RETRY
        _log_err2(_ERR2)
        return False, _ERR2
    finally:
        _REFRESH_LOCK2.release()


def _refresh_worker2():
    global _REFRESHING2
    try:
        _refresh_now2()
    except Exception:
        pass
    finally:
        with _LOCK:
            _REFRESHING2 = False


def _kick_refresh2():
    global _REFRESHING2
    with _LOCK:
        if _REFRESHING2 or time.time() < _NEXT_TRY2:
            return
        _REFRESHING2 = True
    threading.Thread(target=_refresh_worker2, daemon=True, name="users-cache2").start()


def get_users2(nonblock=False):
    """返回追新 Emby 的 (users, err)；口径与 get_users 相同（stale-while-revalidate）。

    nonblock=True：绝不同步等上游（缓存没数据/刚失效时立刻返回旧值或 None，
    刷新交给后台线程）——Bot 命令热路径用这个，避免 Emby 慢时整条命令被拖住。
    """
    try:
        from app.core.config import cfg
        if not (cfg.get("emby2_host") or "").strip() or not (cfg.get("emby2_api_key") or "").strip():
            return [], None
    except Exception:
        return [], None
    now = time.time()
    with _LOCK:
        data, ts = _DATA2, _TS2
    if data is not None:
        age = now - ts
        if age <= TTL:
            return data, None
        if ts > 0:
            # 过期（包括长时间无人访问超过 STALE_MAX）：先返回旧值，刷新交后台。
            # 只有 ts == 0 才是 invalidate() 主动失效，必须同步等到新数据。
            _kick_refresh2()
            return data, None
        if nonblock:
            _kick_refresh2()
            return data, None
        _refresh_now2(seen_ts=ts, timeout=8.0, wait_lock=False)
        with _LOCK:
            if _DATA2 is not None:
                return _DATA2, None
            return None, _ERR2 or "媒体服务器无法连接"
    if nonblock:
        _kick_refresh2()
        return None, _ERR2 or "媒体服务器无法连接"
    _refresh_now2(timeout=10.0)
    with _LOCK:
        if _DATA2 is not None:
            return _DATA2, None
        return None, _ERR2 or "媒体服务器无法连接"


def _log_err(err):
    global _LAST_ERR_LOG
    now = time.time()
    with _LOCK:
        if now - _LAST_ERR_LOG < 300:
            return
        _LAST_ERR_LOG = now
    logger.warning("[用户缓存] 上游 /Users 不可用: %s；5 分钟内不再重复记录", err)


def _refresh_now(seen_ts=0.0, timeout=FETCH_TIMEOUT, wait_lock=True):
    """同步刷新；同一时刻只有一个线程真正发请求，其余线程复用其结果。

    wait_lock=False：若已有后台刷新在跑，立刻返回（调用方先用旧值），不排队干等。
    """
    global _DATA, _TS, _ERR, _NEXT_TRY
    if wait_lock:
        _REFRESH_LOCK.acquire()
    elif not _REFRESH_LOCK.acquire(False):
        return False, ""
    try:
        with _LOCK:
            if _DATA is not None and _TS > seen_ts:
                return True, ""          # 别的线程刚拉完，直接用
            if time.time() < _NEXT_TRY:
                return False, _ERR or "上游暂不可用"
        data, err = _fetch(timeout)
        with _LOCK:
            if data is not None:
                _DATA, _TS, _ERR = data, time.time(), ""
                return True, ""
            _ERR = err or "媒体服务器无法连接"
            _NEXT_TRY = time.time() + MIN_RETRY
        _log_err(_ERR)
        return False, _ERR
    finally:
        _REFRESH_LOCK.release()


def _refresh_worker():
    global _REFRESHING
    try:
        _refresh_now()
    except Exception:                # 后台线程不允许把异常抛到无处可去的地方
        pass
    finally:
        with _LOCK:
            _REFRESHING = False


def _kick_refresh():
    """后台单飞刷新：已有刷新在跑、或刚失败过就跳过。"""
    global _REFRESHING
    with _LOCK:
        if _REFRESHING or time.time() < _NEXT_TRY:
            return
        _REFRESHING = True
    threading.Thread(target=_refresh_worker, daemon=True, name="users-cache").start()


def get_users(nonblock=False):
    """返回 (users, err)。有旧值时绝不阻塞；完全没数据时才同步拉一次。

    nonblock=True：任何情况下都不同步等上游，没有可用缓存就返回 None 并让
    后台去刷新——供 Bot 命令热路径使用（Emby 慢时不能拖住整条命令）。
    """
    now = time.time()
    with _LOCK:
        data, ts = _DATA, _TS
    if data is not None:
        age = now - ts
        if age <= TTL:
            return data, None
        if ts > 0:
            # 过期（包括超过 STALE_MAX）：先旧值、后台刷新，绝不阻塞 bot/面板。
            _kick_refresh()
            return data, None
        # ts == 0：invalidate() 主动失效；后台正在刷新就先返回旧值，不排队等
        if nonblock:
            _kick_refresh()
            return data, None
        _refresh_now(seen_ts=ts, timeout=8.0, wait_lock=False)
        with _LOCK:
            if _DATA is not None:
                return _DATA, None
            return None, _ERR or "媒体服务器无法连接"

    if nonblock:
        _kick_refresh()
        return None, _ERR or "媒体服务器无法连接"
    _refresh_now(timeout=10.0)
    with _LOCK:
        if _DATA is not None:
            return _DATA, None
        return None, _ERR or "媒体服务器无法连接"


def get_name_map():
    """Id → Name。报表里给 UserId 显示成人名用。"""
    users, _err = get_users()
    out = {}
    for u in users or []:
        try:
            uid = str(u.get("Id") or "")
        except AttributeError:
            continue
        if uid:
            out[uid] = str(u.get("Name") or "")
    return out


def get_admin_id():
    """管理员 Id（``/Items/{id}`` 404，取详情必须走 /Users/{uid}/Items/{id}）。"""
    users, _err = get_users()
    if not users:
        return ""
    first = ""
    for u in users:
        uid = str(u.get("Id") or "")
        if uid and not first:
            first = uid
        if uid and (u.get("Policy") or {}).get("IsAdministrator"):
            return uid
    return first


def peek_admin_id(which=1):
    """非阻塞读当前缓存里的管理员 Id（没有缓存时返回空串，不发任何网络请求）。"""
    try:
        w = 2 if str(which).strip() in ("2", "emby2") else 1
    except Exception:
        w = 1
    with _LOCK:
        data = _DATA2 if w == 2 else _DATA
    if not data:
        return ""
    first = ""
    for u in data:
        try:
            uid = str(u.get("Id") or "")
            if uid and not first:
                first = uid
            if uid and (u.get("Policy") or {}).get("IsAdministrator"):
                return uid
        except Exception:
            continue
    return first


def peeking_user(uid):
    """非阻塞读当前缓存里的单条用户记录；没有缓存返回 None。"""
    try:
        uid = str(uid or "")
    except Exception:
        return None
    if not uid:
        return None
    with _LOCK:
        data = _DATA
    for u in data or []:
        try:
            if str(u.get("Id") or "") == uid:
                return u
        except Exception:
            continue
    return None


def patch_user(which, uid, **fields):
    """就地更新缓存里的某条用户记录（如头像上传后的 PrimaryImageTag）。

    不触发 /Users 全量重拉，下一次读取立刻能拿到新值；找不到缓存时静默跳过。
    """
    if not uid or not fields:
        return False
    try:
        w = 2 if str(which).strip() in ("2", "emby2") else 1
    except Exception:
        w = 1
    uid = str(uid)
    with _LOCK:
        data = _DATA2 if w == 2 else _DATA
        if not data:
            return False
        hit = False
        for u in data:
            try:
                if str(u.get("Id") or "") == uid:
                    u.update(fields)
                    hit = True
            except Exception:
                continue
        return hit


def _reset2():
    """测试/重载用：重置追新缓存状态。"""
    global _DATA2, _TS2, _ERR2, _NEXT_TRY2, _REFRESHING2
    with _LOCK:
        _DATA2, _TS2, _ERR2, _NEXT_TRY2, _REFRESHING2 = None, 0.0, "", 0.0, False


def invalidate():
    """用户增删改后调用：让下一次读取拿到新数据。

    把时间戳清零（等价于「旧值已过期到不可用」），并立刻在后台预热，
    这样管理员紧接着刷新列表时通常已经是新数据，最坏也只是等一次刷新。
    """
    global _TS, _NEXT_TRY, _TS2, _NEXT_TRY2
    with _LOCK:
        _TS = 0.0
        _NEXT_TRY = 0.0
        _TS2 = 0.0
        _NEXT_TRY2 = 0.0
    _kick_refresh()
    try:
        _kick_refresh2()
    except Exception:
        pass


def stats():
    with _LOCK:
        return {
            "age": round(time.time() - _TS, 1) if _DATA is not None else None,
            "count": len(_DATA or []),
            "refreshing": _REFRESHING,
            "last_err": _ERR,
        }

# ----- 后台保温线程：让 /Users 缓存始终在 TTL 内，Bot 首条命令/管理员校验不再同步等 Emby -----
_WARMER_STARTED = False
_WARMER_LOCK = threading.Lock()
WARM_INTERVAL = 120.0


def _warmer_loop(interval=WARM_INTERVAL):
    while True:
        try:
            with _LOCK:
                ts = _TS
            _refresh_now(seen_ts=ts)
        except Exception:
            pass
        try:
            from app.core.config import cfg
            if (cfg.get("emby2_host") or "").strip() and (cfg.get("emby2_api_key") or "").strip():
                with _LOCK:
                    ts2 = _TS2
                _refresh_now2(seen_ts=ts2)
        except Exception:
            pass
        time.sleep(interval)


def start_warmer(interval=WARM_INTERVAL):
    """幂等启动后台保温线程（只开一个）。"""
    global _WARMER_STARTED
    with _WARMER_LOCK:
        if _WARMER_STARTED:
            return
        _WARMER_STARTED = True
    threading.Thread(target=_warmer_loop, args=(interval,), daemon=True,
                     name="users-cache-warmer").start()
