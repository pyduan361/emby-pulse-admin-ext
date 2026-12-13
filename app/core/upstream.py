"""上游（媒体服务器）请求韧性：短超时 + 单次重试 + 熔断 + 日志限流。

背景：``em.mlhyy.top:5895`` 偶发 DNS 解析失败和 Read timeout。风控天眼每
60 秒抓一次 ``/Sessions``，原来直接用 ``requests.get(timeout=10)``：
- 一次抖动就要白等 10s，还可能把同一轮扫描卡住；
- 每次失败都 ``logger.error``，DNS 故障几分钟就能刷出几十条同样的错误；
- 上游挂了也照旧每个周期去撞，没有任何退避。

这个模块把这些统一成：连接 3.5s / 读取 6s 的短超时、失败重试 1 次、
连续 3 次失败后熔断 60s（期间直接返回 None，不再发请求），
并且同样的错误 5 分钟内只记一条 WARNING。返回 ``None`` 表示「本轮上游不可用」，
调用方按空数据处理即可，不需要再包一层 try。
"""
import logging
import threading
import time

import requests

logger = logging.getLogger("uvicorn")

# 连接超时 3.5s：DNS 抖动通常在这个量级就能失败返回，不会拖住后台线程。
DEFAULT_TIMEOUT = (3.5, 6.0)
FAIL_THRESHOLD = 3
COOL_DOWN = 60.0
LOG_GAP = 300.0

_LOCK = threading.Lock()
_STATE = {}


def _state(key):
    with _LOCK:
        return _STATE.setdefault(key, {
            "fails": 0,
            "open_until": 0.0,
            "last_log": 0.0,
            "last_err": "",
            "last_ok": 0.0,
        })


def is_open(key="emby"):
    """熔断是否生效（生效期间不应再向上游发请求）。"""
    with _LOCK:
        return time.time() < _STATE.get(key, {}).get("open_until", 0.0)


def breaker_status(key="emby"):
    with _LOCK:
        s = dict(_STATE.get(key) or {})
    return {
        "key": key,
        "open": time.time() < s.get("open_until", 0.0),
        "retry_in": max(0.0, round(s.get("open_until", 0.0) - time.time(), 1)),
        "fails": s.get("fails", 0),
        "last_err": s.get("last_err", ""),
        "last_ok": s.get("last_ok", 0.0),
    }


def _log_failure(s, key, err, opened):
    now = time.time()
    if now - s["last_log"] < LOG_GAP:
        return
    s["last_log"] = now
    tail = "，进入 %.0fs 熔断" % COOL_DOWN if opened else ""
    logger.warning("[上游] %s 请求失败(%s)%s；相同错误 %.0f 分钟内不再重复记录",
                   key, err, tail, LOG_GAP / 60)


def resilient_get(url, headers=None, timeout=DEFAULT_TIMEOUT, retries=1, key="emby", **kwargs):
    """带重试与熔断的 GET；上游不可用时返回 None（不抛异常）。"""
    s = _state(key)
    if time.time() < s["open_until"]:
        return None

    err = ""
    for attempt in range(int(retries) + 1):
        try:
            res = requests.get(url, headers=headers, timeout=timeout, **kwargs)
            if res.status_code < 500:
                with _LOCK:
                    s["fails"] = 0
                    s["open_until"] = 0.0
                    s["last_ok"] = time.time()
                return res
            err = "HTTP %s" % res.status_code
        except Exception as e:  # 网络 / DNS / 超时 / JSON 之外的一切
            err = "%s: %s" % (type(e).__name__, str(e)[:120] or "no message")
        if attempt < retries:
            time.sleep(0.4 * (attempt + 1))

    with _LOCK:
        s["fails"] += 1
        s["last_err"] = err
        opened = False
        if s["fails"] >= FAIL_THRESHOLD:
            s["open_until"] = time.time() + COOL_DOWN
            s["fails"] = 0
            opened = True
    _log_failure(s, key, err, opened)
    return None
