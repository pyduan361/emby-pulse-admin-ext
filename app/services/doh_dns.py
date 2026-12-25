"""部分机房（香港等）系统 DNS 会把 TMDB 域名污染成假 IP（实测 api.themoviedb.org
解析到 103.230.123.190），导致登录页海报墙 / 热门 / 求片搜索全部超时。

这里在 socket.getaddrinfo 层做兜底：对白名单域名先用 DoH（IP 直连，不依赖系统 DNS）
拿真实 IPv4，再交给 requests/urllib3 正常建连 —— Host 头与 TLS SNI 不受影响。
DoH 自身用 IP 字面量请求，不会触发补丁，无递归风险。
"""
import logging
import socket
import threading
import time

import requests

# 与项目其它模块保持一致：日志走 uvicorn logger（容器里没有安装 loguru）
logger = logging.getLogger("uvicorn")

# 需要走 DoH 的域名（TMDB API / 图片 CDN）
DOMAINS = ("api.themoviedb.org", "image.tmdb.org")

# DoH 端点全部用 IP 字面量：系统 DNS 被污染时仍可用
_DOH_JSON = "application/dns-json"
DOH_ENDPOINTS = (
    ("https://1.1.1.1/dns-query", {"accept": _DOH_JSON}),
    ("https://223.5.5.5/resolve", {}),
)

_TTL = 300.0          # 解析结果缓存（秒）
_FAIL_HOLD = 30.0     # DoH 失败后的最短重试间隔（秒），避免每个请求都卡 6s

_lock = threading.Lock()
_cache = {}           # domain -> (ips, expire_at)
_fail_at = 0.0        # 最近一次 DoH 全失败时间
_orig = None          # 原始 getaddrinfo（install 后保存）


def _doh(url, headers, domain):
    try:
        r = requests.get(url, params={"name": domain, "type": "A"},
                         headers=headers, timeout=5)
        if r.status_code != 200:
            return []
        data = r.json()
        ips = []
        for a in (data.get("Answer") or []):
            if a.get("type") == 1:
                ip = str(a.get("data") or "").strip()
                if ip.count(".") == 3 and all(0 <= int(x) <= 255 for x in ip.split(".")):
                    ips.append(ip)
        return list(dict.fromkeys(ips))
    except Exception:
        return []


def resolve(domain):
    """返回 domain 的真实 IPv4 列表（DoH + 进程内缓存），失败返回 []。"""
    global _fail_at
    now = time.time()
    with _lock:
        hit = _cache.get(domain)
        if hit and hit[1] > now:
            return list(hit[0])
    if now - _fail_at < _FAIL_HOLD:
        return []
    ips = []
    for url, headers in DOH_ENDPOINTS:
        ips = _doh(url, headers, domain)
        if ips:
            break
    with _lock:
        if ips:
            _cache[domain] = (ips, now + _TTL)
        else:
            _fail_at = now
            logger.warning(f"[DoH] {domain} 解析失败（DoH 端点均不可用）")
    return ips


def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    name = host.decode("ascii", "ignore") if isinstance(host, bytes) else host
    if name in DOMAINS and family in (0, socket.AF_INET):
        try:
            ips = resolve(name)
        except Exception:
            ips = []
        if ips:
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port))
                    for ip in ips]
    return _orig(host, port, family, type, proto, flags)


def install():
    """安装 DoH 解析补丁（幂等）。"""
    global _orig
    if _orig is not None:
        return
    _orig = socket.getaddrinfo
    socket.getaddrinfo = _patched_getaddrinfo


def uninstall():
    """恢复原始 getaddrinfo（测试用）。"""
    global _orig
    if _orig is not None:
        socket.getaddrinfo = _orig
        _orig = None


def clear_cache():
    global _fail_at
    with _lock:
        _cache.clear()
        _fail_at = 0.0
