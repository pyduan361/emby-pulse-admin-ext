"""登录暴力破解防护。

按 (来源 IP, 账号) 计数，而不是按 IP 一刀切——面板通常挂在反代后面，
所有请求的来源 IP 都是反代地址，按 IP 计数会把全站用户一起锁死。

规则：同一 IP + 同一账号，5 分钟内失败 5 次，锁定 5 分钟。
纯内存实现，进程重启即清空，不落库、不依赖 Redis。
"""

import threading
import time

WINDOW = 300        # 统计窗口：5 分钟
MAX_FAILS = 5       # 窗口内允许的失败次数
LOCK_FOR = 300      # 触发后锁定时长：5 分钟
MAX_ENTRIES = 5000  # 字典上限，防止被刷爆内存

_lock = threading.Lock()
_fails: dict[str, list[float]] = {}


def client_ip(request) -> str:
    """取真实来源 IP。反代透传优先，避免所有请求都算成反代地址。"""
    try:
        xff = request.headers.get("x-forwarded-for") or ""
        if xff:
            return xff.split(",")[0].strip()
        real = request.headers.get("x-real-ip")
        if real:
            return real.strip()
        client = getattr(request, "client", None)
        return getattr(client, "host", "") or "unknown"
    except Exception:
        return "unknown"


def _key(request, username: str) -> str:
    return f"{client_ip(request)}|{(username or '').strip().lower()}"


def _prune(arr: list[float], now: float) -> list[float]:
    return [t for t in arr if now - t < WINDOW]


def is_locked(request, username: str) -> tuple[bool, int]:
    """返回 (是否处于锁定, 剩余秒数)。"""
    k = _key(request, username)
    now = time.time()
    with _lock:
        arr = _prune(_fails.get(k, []), now)
        if arr:
            _fails[k] = arr
        else:
            _fails.pop(k, None)

        if len(arr) >= MAX_FAILS:
            # 从最早一次失败算起，满 WINDOW 后自动解锁
            remain = int(WINDOW - (now - arr[0]))
            if remain <= 0:
                _fails.pop(k, None)
                return False, 0
            return True, min(remain, LOCK_FOR)
        return False, 0


def record_failure(request, username: str) -> None:
    k = _key(request, username)
    now = time.time()
    with _lock:
        arr = _prune(_fails.get(k, []), now)
        arr.append(now)
        _fails[k] = arr

        if len(_fails) > MAX_ENTRIES:
            stale = [x for x, v in _fails.items() if not v or now - v[-1] > WINDOW]
            for x in stale:
                _fails.pop(x, None)


def record_success(request, username: str) -> None:
    with _lock:
        _fails.pop(_key(request, username), None)


def describe(seconds: int) -> str:
    return f"{max(1, seconds // 60)} 分钟"
