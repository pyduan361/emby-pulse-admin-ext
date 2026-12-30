import threading
import queue
import time
import requests
import datetime
import io
import os
import logging
import urllib.parse
import json 
import re
import html
import ipaddress
import socket
import sqlite3
import urllib3
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from app.core.config import cfg, REPORT_COVER_URL, FALLBACK_IMAGE_URL, FONT_PATH
from app.core.database import query_db, get_base_filter, add_sys_notification, DB_PATH, DB_WRITE_LOCK
from app.services.report_service import report_gen, HAS_PIL
from app.core.event_bus import bus
from app.services import bot_admin
from app.services import bot_user
from app.services import admin_ops
from app.services import playback_merge

# 禁用 HTTPS 测速时的无用警告
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger("uvicorn")


def _safe_err(e):
    """异常文本脱敏：requests 的报错里带着 /bot<token>/getUpdates，直接落盘等于泄露凭据。"""
    msg = f"{type(e).__name__}: {e}"
    msg = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot<token>", msg)
    msg = re.sub(r"\b(\d{8,10}:[A-Za-z0-9_-]{30,})\b", "<token>", msg)
    return msg[:200]


def _log_cmd_hint(text) -> str:
    """日志里只保留指令名，绝不落参数（/bind 后面是账号密码），普通文本只记长度。"""
    t = str(text or "")
    head = t.strip().split(" ", 1)[0] if t.strip() else ""
    return head[:24] if head.startswith("/") else ""


def _strip_tags(s: str) -> str:
    """HTML 发送被拒时的兜底：把标签剥掉，实体还原。"""
    try:
        import html as _html
        return _html.unescape(re.sub(r"<[^>]+>", "", s or ""))
    except Exception:
        return re.sub(r"<[^>]+>", "", s or "")


# ==============================================================
# 多 Emby（常规 / 追新）：实例选择与线程上下文
# ==============================================================
_SRC_CTX = threading.local()


def _em2_on() -> bool:
    try:
        from app.core import emby_multi as _em
        return bool(_em.emby2_configured())
    except Exception:
        return False


def _whichs() -> list:
    return [1, 2] if _em2_on() else [1]


def _allowed_whichs(cid) -> list:
    """按当前 TG 用户的绑定来源裁剪可访问实例，普通用户不暴露无权实例的信息。"""
    try:
        from app.services import bot_user as _bu
        return _bu._allowed_whichs(cid)
    except Exception:
        return _whichs()


def _emby_conn(which=1):
    """按台取 (host, api_key)；追新未配置时返回 ('', '')。"""
    w = 2 if str(which) == "2" else 1
    if w == 2:
        return (str(cfg.get("emby2_host") or "").rstrip("/"),
                str(cfg.get("emby2_api_key") or ""))
    return (str(cfg.get("emby_host") or "").rstrip("/"),
            str(cfg.get("emby_api_key") or ""))


def _src_which() -> int:
    return 2 if getattr(_SRC_CTX, "which", 1) == 2 else 1


def _set_src_which(w) -> int:
    prev = _src_which()
    _SRC_CTX.which = 2 if str(w) == "2" else 1
    return prev


def _item_which(obj) -> int:
    try:
        return 2 if str((obj or {}).get("_Which") or 1) == "2" else 1
    except Exception:
        return 1


def _which_cn(w) -> str:
    return "追新" if str(w) == "2" else "常规"


class _use_which:
    """with 块内把默认实例切到指定台：给只认单台的取图/详情调用跟随来源。"""

    def __init__(self, w):
        self.w = 2 if str(w) == "2" else 1
        self.prev = 1

    def __enter__(self):
        self.prev = _src_which()
        _set_src_which(self.w)
        return self.w

    def __exit__(self, *a):
        _set_src_which(self.prev)
        return False


def _lib_key(item_id, which=1) -> str:
    """library_seen 主键：追新加 '2:' 前缀，与常规的库隔离。"""
    return f"2:{item_id}" if int(which or 1) == 2 else str(item_id)


def _public_base(which=1) -> str:
    """按台取对外的 Emby 访问地址（用于播放跳转链接）。"""
    if str(which) == "2":
        try:
            from app.core.emby_multi import public_host_of as _pub
            h = _pub(2)
            if h:
                return h.rstrip("/")
        except Exception:
            pass
        return str(cfg.get("emby2_host") or "").rstrip("/")
    return str(cfg.get_main_public_url() or cfg.get("emby_host") or "").rstrip("/")


_WEBHOOK_WHICH_CACHE = {}


def _resolve_webhook_which(data) -> int:
    """Webhook 来自哪台 Emby：按 payload 的 Server.Id 反查，认不出默认常规。"""
    if not _em2_on():
        return 1
    try:
        sid = str(((data or {}).get("Server") or {}).get("Id")
                  or (data or {}).get("ServerId") or "").strip()
    except Exception:
        sid = ""
    if not sid:
        return 1
    hit = _WEBHOOK_WHICH_CACHE.get(sid)
    if hit and time.time() - hit[1] < 3600:
        return hit[0]
    found, any_ok = 1, False
    for w in (1, 2):
        host, key = _emby_conn(w)
        if not host or not key:
            continue
        try:
            r = requests.get(f"{host}/emby/System/Info?api_key={key}", timeout=3)
            if r.status_code == 200:
                any_ok = True
                if str((r.json() or {}).get("Id") or "") == sid:
                    found = w
                    break
        except Exception:
            pass
    if any_ok:
        _WEBHOOK_WHICH_CACHE[sid] = (found, time.time())
    return found


class _TgNetwork:
    """Telegram 出网兜底（对齐 hermes 的 hostname-preserving 方案）。

    2026-12-14 13:00–18:28 面板 bot 连续 5 小时 `Max retries exceeded`，
    单纯重试打不出去。这里改成：DoH 先拿到 IPv4 字面量，TCP 直连 IP，
    而 Host 头与 TLS SNI 仍然是 api.telegram.org —— 证书校验完全不受影响。
    对 requests 透明，靠替换 socket.getaddrinfo 实现。
    """

    HOST = "api.telegram.org"
    # 149.154.160.0/20 段的 Bot API 入口，DoH 也失联时的最后保险
    SEED = ("149.154.166.110", "149.154.167.220", "149.154.167.222",
            "149.154.167.191", "149.154.175.50", "149.154.175.53")
    # DoH 用 IP 字面量 + Host 头访问：服务器/容器的系统 DNS 本身可能把
    # cloudflare-dns.com / dns.alidns.com 也解析到黑洞，按域名访问 DoH 会失败
    # （之前 DoH 全挂、线路池只剩两个种子 IP，Telegram 就时通时断）。
    DOH = (
        ("https://1.1.1.1/dns-query", {"name": HOST, "type": "A"}, {"Host": "cloudflare-dns.com"}),
        ("https://8.8.8.8/resolve", {"name": HOST, "type": "A"}, {"Host": "dns.google"}),
        ("https://223.5.5.5/resolve", {"name": HOST, "type": "A"}, {"Host": "dns.alidns.com"}),
        ("https://cloudflare-dns.com/dns-query", {"name": HOST, "type": "A"}, {}),
    )
    REFRESH_S = 1800

    def __init__(self):
        self._ips = []
        self._ts = 0.0
        self._orig = None
        self._lock = threading.Lock()

    # ---- DoH ----
    def _doh(self, url, params, headers=None):
        try:
            h = {"accept": "application/dns-json"}
            if headers:
                h.update(headers)
            r = requests.get(url, params=params, timeout=3, headers=h, verify=False)
            if r.status_code != 200:
                return []
            data = r.json()
            ips = []
            for a in (data.get("Answer") or []):
                if a.get("type") == 1:
                    ip = str(a.get("data") or "").strip()
                    if ip.count(".") == 3:
                        ips.append(ip)
            return ips
        except Exception:
            return []

    def _probe(self, ip, timeout=1.6):
        """TLS 握手探活：确认这个 IP 真能承载 api.telegram.org 的 TLS。"""
        try:
            import ssl as _ssl
            ctx = _ssl.create_default_context()
            with socket.create_connection((ip, 443), timeout=timeout) as s:
                with ctx.wrap_socket(s, server_hostname=self.HOST):
                    return True
        except Exception:
            return False

    def _order(self, candidates):
        """并发探活，能用的排前面；全挂则保留原顺序兜底（不把池清空）。"""
        uniq = list(dict.fromkeys(candidates))
        if not uniq:
            return []
        ok = {}
        try:
            from concurrent.futures import ThreadPoolExecutor as _TPE
            with _TPE(max_workers=min(6, len(uniq))) as ex:
                futs = {ex.submit(self._probe, ip): ip for ip in uniq}
                for f in futs:
                    ip = futs[f]
                    try:
                        ok[ip] = bool(f.result(timeout=3))
                    except Exception:
                        ok[ip] = False
        except Exception:
            return uniq
        good = [ip for ip in uniq if ok.get(ip)]
        bad = [ip for ip in uniq if not ok.get(ip)]
        if bad:
            logger.info(f"[Bot网络] 探活淘汰 {len(bad)} 个不可用 IP: {','.join(bad)}")
        # 只要还有可用线路，就把探活失败的 IP 直接移出线路池：留在池子尾部看似
        # 「兜底」，实际每次新建连接都会按 getaddrinfo 顺序逐个尝试，一个黑洞 IP
        # 就要白等满 connect timeout（3s），6 个里 4 个不通时单次请求可被拖到 12s+。
        return good if good else uniq

    def refresh(self, force=False):
        now = time.time()
        with self._lock:
            if not force and self._ips and now - self._ts < self.REFRESH_S:
                return list(self._ips)
        ips = []
        try:
            import urllib3 as _u3
            _u3.disable_warnings(_u3.exceptions.InsecureRequestWarning)
        except Exception:
            pass
        for item in self.DOH:
            url, params = item[0], item[1]
            headers = item[2] if len(item) > 2 else {}
            ips = self._doh(url, params, headers)
            if ips:
                break
        if not ips:
            ips = list(self.SEED)
            logger.warning("[Bot网络] DoH 均不可用，回落到种子 IP")
        # DoH 拿到的真实记录 + 种子 IP 一起探活排序
        ordered = self._order(list(ips) + list(self.SEED))
        with self._lock:
            self._ips = ordered
            self._ts = now
        logger.info(f"[Bot网络] 线路池={','.join(self._ips)}")
        return list(self._ips)

    def rotate(self):
        """连接失败后换下一条线路。

        不再把 _ts 置 0：之前每次断连都会强制重新走一遍 DoH，线路切换本身
        只要换 IP 顺序即可，保留原线路池有效期能省掉一次 DNS 往返。
        但整池都轮过一遍仍失败时（全部线路同时不可用），说明池子已过期，
        置 _ts=0 让下一次连接重新 DoH + 探活，避免在死池上一直打转。
        """
        with self._lock:
            if len(self._ips) > 1:
                self._ips.append(self._ips.pop(0))
            self._rot = getattr(self, "_rot", 0) + 1
            if self._rot >= max(1, len(self._ips)):
                self._rot = 0
                self._ts = 0.0
            return self._ips[0] if self._ips else None

    def current(self):
        with self._lock:
            return self._ips[0] if self._ips else "系统DNS"

    # ---- getaddrinfo 补丁 ----
    def install(self):
        if self._orig is not None:
            return
        try:
            self.refresh()
        except Exception:
            pass
        orig = socket.getaddrinfo
        net = self

        def patched(host, port, family=0, type=0, proto=0, flags=0):
            if host == net.HOST:
                try:
                    ips = net.refresh()
                except Exception:
                    ips = []
                if ips:
                    # 只返回当前主线路这一条：urllib3 会按 getaddrinfo 的返回顺序
                    # 逐个尝试，把整个线路池都返回出去时，排在后面的坏 IP 每次都要
                    # 等满 connect timeout；只给一条，失败后由 rotate() 换下一条重试。
                    return [(socket.AF_INET, socket.SOCK_STREAM,
                             socket.IPPROTO_TCP, "", (ips[0], port))]
            return orig(host, port, family, type, proto, flags)

        socket.getaddrinfo = patched
        self._orig = orig

        # Telegram API 长连接复用：每次 sendMessage/editMessage/answerCallbackQuery
        # 都重新 TCP+TLS 握手会白花 0.3~0.6s，按钮点击和回复体感发涩。
        # 只对 api.telegram.org 走线程本地 Session 连接池，其它域名保持 requests 原行为。
        try:
            if not getattr(requests, "_ep_tg_pooled", False):
                _local = threading.local()
                _orig_post = requests.post
                _orig_get = requests.get

                def _sess():
                    s = getattr(_local, "s", None)
                    if s is None:
                        s = requests.Session()
                        ad = requests.adapters.HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
                        s.mount("https://", ad)
                        s.mount("http://", ad)
                        _local.s = s
                    return s

                def _pooled_post(url, *a, **kw):
                    if "api.telegram.org" in str(url):
                        return _sess().post(url, *a, **kw)
                    return _orig_post(url, *a, **kw)

                def _pooled_get(url, *a, **kw):
                    if "api.telegram.org" in str(url):
                        return _sess().get(url, *a, **kw)
                    return _orig_get(url, *a, **kw)

                requests.post = _pooled_post
                requests.get = _pooled_get
                requests._ep_tg_pooled = True
        except Exception as e:
            logger.warning(f"[Bot网络] 长连接池安装失败: {e}")


tgnet = _TgNetwork()

_ADMIN_ID_CACHE = {}


def get_admin_id(which=1):
    w = 2 if str(which) == "2" else 1
    if w == 2 and not _em2_on():
        return None
    host, key = _emby_conn(w)
    if not key or not host: return None
    ck = (w, host, key[-6:])
    hit = _ADMIN_ID_CACHE.get(ck)
    if hit and time.time() - hit[1] < 600:
        return hit[0]
    # 先读全站 /Users 缓存（不阻塞、不额外打 Emby 慢接口）
    try:
        from app.core import users_cache as _uc
        aid = _uc.peek_admin_id(w)
        if aid:
            _ADMIN_ID_CACHE[ck] = (aid, time.time())
            return aid
    except Exception:
        pass
    try:
        res = requests.get(f"{host}/emby/Users?api_key={key}", timeout=3)
        if res.status_code == 200:
            users = res.json() or []
            aid = None
            for u in users:
                if u.get("Policy", {}).get("IsAdministrator"):
                    aid = u.get('Id'); break
            if not aid and users:
                aid = users[0].get('Id')
            if aid:
                _ADMIN_ID_CACHE[ck] = (aid, time.time())
            return aid
    except: pass
    return None

def init_notify_rules_db():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS notify_mutes (
            user_id TEXT,
            event_type TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, event_type)
        )''')
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Failed to create notify_mutes table: {e}")

init_notify_rules_db()

class SystemDaemon:
    def __init__(self):
        self.running = False
        self.schedule_thread = None 
        self.library_queue = []
        self.library_lock = threading.Lock()
        self.library_thread = None
        self.last_check_min = -1
        self.last_sync_min = -1
        self.last_scan_ts = 0.0
        self.notifier = None  # 由 Orchestrator 注入，定时注册结束播报要用
        bus.subscribe("webhook.received", self.on_webhook_event)
        
    def start(self):
        if self.running: return
        self.running = True
        self.schedule_thread = threading.Thread(target=self._scheduler_loop, daemon=True)
        self.schedule_thread.start()
        self.library_thread = threading.Thread(target=self._library_notify_loop, daemon=True)
        self.library_thread.start()
        self.scan_thread = threading.Thread(target=self._library_scan_loop, daemon=True)
        self.scan_thread.start()
        self.stats_thread = threading.Thread(target=self._stats_push_loop, daemon=True)
        self.stats_thread.start()
        self.tg_sync_thread = threading.Thread(target=self._tg_sync_loop, daemon=True)
        self.tg_sync_thread.start()
        print("🧠 System Daemon Started (Event Subsystem Online)")

    def stop(self): self.running = False

    def _library_scan_loop(self):
        """库扫描线程：热探针 + 按 library_scan_interval 的全量兜底。

        探针从 30 秒 default 缩短到更密的周期，发现库指纹变化后也不再用固定
        20 秒傻等：只等 library_probe_debounce（默认 3 秒）让 Emby 把同批多集
        写齐，然后立刻窄窗口比对推送。

        关键修复：扫描结束后的签名必须用「扫描前」的探针值。原来扫描完马上
        重新取最新条目当签名，扫描期间新落盘的那一条会被直接吞进签名里，
        探针下一轮不再认为有变化，只能等 10 分钟后的全量兜底。
        """
        # 入库通知只走 Emby Webhook：Emby 推 library.new，面板收到后转发频道，
        # 不再由面板定时全量扫描/热探针主动探测库（会抢在 Emby 落齐元数据前推送，
        # 导致缺海报/缺大小、重复推送并和 webhook 撞车抢 DB）。
        # 如需临时恢复主动兜底，显式配 library_active_scan_enable=true。
        if not cfg.get("library_active_scan_enable"):
            logger.info("[库扫描] 主动探测/定时扫描已停用：入库通知只走 Emby Webhook 转发")
            return
        logger.info("[库扫描] 独立扫描线程已启动（library_active_scan_enable=true）")
        last_full = 0.0
        sig = None
        while self.running:
            tick = 10
            try:
                tick = max(5, int(cfg.get("library_probe_interval") or 10))
                try:
                    probe_wait = max(0.0, float(cfg.get("library_probe_debounce", 3) or 0))
                except Exception:
                    probe_wait = 3.0
                if cfg.get("library_scan_enable") and self.notifier is not None:
                    full_every = max(60, int(cfg.get("library_scan_interval") or 10) * 60)
                    now = time.time()
                    if (now - last_full) >= full_every:
                        # 先取签名再扫：扫描期间进来的新条目下一轮仍会被探针发现
                        before = self.notifier.library_probe_sig()
                        logger.info("[库扫描] 开始本轮全量比对")
                        self.notifier.scan_library_new()
                        last_full = time.time()
                        sig = before or sig
                    else:
                        cur = self.notifier.library_probe_sig()
                        if cur and sig and cur != sig:
                            # 只停一小拍收齐同批多集，不再干等 20 秒
                            if probe_wait > 0 and self.running:
                                time.sleep(probe_wait)
                            # 以真正开始比对前的指纹为已处理边界
                            before = self.notifier.library_probe_sig() or cur
                            logger.info("[库扫描] 探针发现新条目，立即比对")
                            self.notifier.scan_library_new(window=800)
                            sig = before
                        elif cur and not sig:
                            sig = cur
            except Exception as e:
                logger.warning(f"[库扫描] 循环异常: {type(e).__name__}: {e}")
            # 分片睡：改配置能较快生效，停服也能及时退出
            try:
                for _ in range(max(1, int(tick / 5))):
                    if not self.running:
                        break
                    time.sleep(5)
            except Exception:
                time.sleep(5)

    def _stats_push_loop(self):
        """榜单定时线程：对齐设定时刻触发；没有设定时间就不推送，不用默认时间。"""
        logger.info("[榜单推送] 定时线程已启动")
        while self.running:
            try:
                wait = 5.0
                if self.notifier is not None:
                    nxt = self.notifier._stats_next_wait()
                    if nxt is None:
                        wait = 5.0
                    elif nxt <= 0:
                        self.notifier._stats_push_once()
                        wait = 1.0
                    else:
                        # 分段睡：改配置能较快生效，最后一段精确睡到目标时刻
                        wait = nxt if nxt <= 15 else 15.0
                time.sleep(max(0.05, wait))
            except Exception as e:
                logger.warning(f"[榜单推送] 循环异常: {type(e).__name__}: {e}")
                for _ in range(12):
                    if not self.running:
                        break
                    time.sleep(5)

    def _tg_sync_loop(self):
        """TG 资料回填线程：每小时一次，补「很久没说话」用户的 @username / 昵称。

        活跃用户靠每条消息实时刷新（bot_user.touch_tg_profile），这里只兜沉默的那部分。
        sync_tg_usernames 内部有 6 小时节流，所以每小时调一次不会打爆 Telegram 接口。
        启动后先等 3 分钟，避开启动风暴和首轮库扫描。
        """
        logger.info("[TG资料] 自动回填线程已启动")
        for _ in range(36):
            if not self.running:
                return
            time.sleep(5)
        while self.running:
            try:
                from app.services.bot_user import sync_tg_usernames
                r = sync_tg_usernames()
                # 每小时一条，方便确认回填线程真的在跑（checked=0 说明都在 6 小时节流窗口内）
                logger.info(
                    f"[TG资料] 自动回填一轮 checked={r.get('checked')} got={r.get('got')} "
                    f"updated={r.get('updated')} failed={r.get('failed')}"
                )
            except Exception as e:
                logger.warning(f"[TG资料] 自动回填异常: {type(e).__name__}: {e}")
            for _ in range(720):  # 720 * 5s = 3600s
                if not self.running:
                    break
                time.sleep(5)

    def on_webhook_event(self, event: str, data: dict):
        # 事件名统一归一：Emby 不同版本会发 ItemAdded / Item Added /
        # item.added / library.new，原来只认带点的写法，带空格或驼峰的事件
        # 直接落到未命中分支，入库通知只能等库扫描兜底，白白晚几十秒。
        ev = re.sub(r"[^a-z0-9]", "", str(event or "").lower())
        data = data if isinstance(data, dict) else {}
        w = _resolve_webhook_which(data)
        if w == 2:
            # 打上来源标记，后续入库/通知/详情/取图都按追新台走
            data = dict(data)
            data["_Which"] = 2
            if isinstance(data.get("Item"), dict):
                _it = dict(data["Item"]); _it["_Which"] = 2; data["Item"] = _it
        if "itemadded" in ev or "librarynew" in ev:
            item = data.get("Item", {})
            if item.get("Id"):
                self.add_library_task(item)
                if item.get("Type") == "Episode":
                    from app.services.calendar_service import calendar_service
                    calendar_service.mark_episode_ready(item.get("SeriesId"), item.get("ParentIndexNumber"), item.get("IndexNumber"))
                    self._clear_gap_record_async(item)
        elif "playbackstart" in ev: bus.publish("notify.playback.start", data)
        elif "playbackstop" in ev: bus.publish("notify.playback.stop", data)
        elif "auth" in ev or "login" in ev: bus.publish("notify.user.login", data)
        elif "delete" in ev or "remove" in ev: bus.publish("notify.item.deleted", data)

    def _auto_finish_request(self, tmdb_id):
        if not tmdb_id: return
        try:
            tid = int(tmdb_id)
            query_db("UPDATE media_requests SET status = 2, updated_at = CURRENT_TIMESTAMP WHERE tmdb_id = ? AND status IN (0, 1, 4)", (tid,))
        except Exception as e: pass

    def _clear_gap_record_async(self, item: dict):
        try:
            if item.get("Type") != "Episode": return
            series_id = str(item.get("SeriesId"))
            season = int(item.get("ParentIndexNumber", -1))
            episode = int(item.get("IndexNumber", -1))
            if season == -1 or episode == -1: return

            query_db("DELETE FROM gap_records WHERE series_id=? AND season_number=? AND episode_number=?", (series_id, season, episode))
            try:
                from app.routers.gaps import state_lock, scan_state
                with state_lock:
                    if scan_state.get("results"):
                        for s in scan_state["results"]:
                            if str(s.get("series_id")) == series_id:
                                s["gaps"] = [ep for ep in s.get("gaps", []) if not (int(ep.get("season")) == season and int(ep.get("episode")) == episode)]
                                if len(s["gaps"]) == 0 and s.get("tmdb_status") in ["Ended", "Canceled"]:
                                    try: query_db("INSERT OR IGNORE INTO gap_perfect_series (series_id, tmdb_id, series_name) VALUES (?, ?, ?)", (series_id, s.get("tmdb_id"), s.get("series_name")))
                                    except: pass
                        scan_state["results"] = [s for s in scan_state["results"] if len(s.get("gaps", [])) > 0]
                        query_db("INSERT OR REPLACE INTO gap_scan_cache (id, result_json, updated_at) VALUES (1, ?, datetime('now', 'localtime'))", (json.dumps(scan_state["results"]),))
            except: pass
        except Exception as e: pass

    def add_library_task(self, item):
        with self.library_lock:
            if not any(x.get('Id') == item.get('Id') and _item_which(x) == _item_which(item)
                       for x in self.library_queue):
                self.library_queue.append(item)

    def _library_notify_loop(self):
        while self.running:
            try:
                with self.library_lock:
                    has_data = len(self.library_queue) > 0
                    start_len = len(self.library_queue)
                if not has_data:
                    time.sleep(1); continue

                # Webhook 入库去抖：原来至少等 15 秒静止、最长 120 秒才推送，
                # 单条电影从 Webhook 到频道要空等十几到几十秒。现在只留
                # library_notify_debounce（默认 2 秒）收齐同一批多集，
                # 持续涌入时最多等 library_notify_maxwait（默认 10 秒）就发。
                try:
                    debounce = max(0.5, float(cfg.get("library_notify_debounce", 2) or 0))
                except Exception:
                    debounce = 2.0
                try:
                    max_wait = max(debounce, float(cfg.get("library_notify_maxwait", 10) or 10))
                except Exception:
                    max_wait = 10.0
                idle_time = 0.0
                waited = 0.0
                last_len = start_len
                step = 0.5
                while idle_time < debounce and waited < max_wait:
                    time.sleep(step)
                    idle_time += step; waited += step
                    with self.library_lock:
                        curr_len = len(self.library_queue)
                        if curr_len > last_len:
                            idle_time = 0.0
                            last_len = curr_len

                items_to_process = []
                with self.library_lock:
                    items_to_process = self.library_queue[:]
                    self.library_queue = []

                if items_to_process: self._process_library_group(items_to_process)
            except Exception as e: time.sleep(5)

    def _process_library_group(self, items):
        groups = defaultdict(list)
        gmeta = {}
        for item in items:
            itype = item.get('Type')
            w = _item_which(item)
            if itype in ['Episode', 'Season'] and item.get('SeriesId'):
                gid = str(item.get('SeriesId')); gk = (w, 's', gid)
            elif itype == 'Series':
                gid = str(item.get('Id')); gk = (w, 's', gid)
            else:
                gid = str(item.get('Id')); gk = (w, 'i', gid)
            groups[gk].append(item)
            gmeta[gk] = gid

        for gk, group_items in groups.items():
            group_id = gmeta[gk]
            w = gk[0]
            try:
                is_tv = any(x.get('Type') in ['Episode', 'Season', 'Series'] for x in group_items)
                if is_tv:
                    fresh_episodes = self._check_fresh_episodes(group_id, which=w)
                    # 去重：Emby 对同一批入库会连发多条 webhook，每次都会把「最近 120 秒
                    # 入库」的全量集数查回来。以前不查 library_seen，同一天入库的整季会被
                    # 一遍遍重推（频道里同一部剧刷几十条），还连带并发写库、Emby 详情超时。
                    fresh_unseen = [e for e in (fresh_episodes or [])
                                    if e.get("Id") and not self._seen_in_library(e.get("Id"), w)]
                    if fresh_unseen:
                        self._push_episodes_by_season(group_id, fresh_unseen, which=w)
                    else:
                        series_item = next((x for x in group_items if x.get('Type') == 'Series'), None)
                        if series_item is not None:
                            if series_item.get("Id") and not self._seen_in_library(series_item.get("Id"), w):
                                self._push_single_item(series_item)
                        else:
                            episodes_only = [x for x in group_items
                                             if x.get('Type') == 'Episode'
                                             and x.get("Id") and not self._seen_in_library(x.get("Id"), w)]
                            if episodes_only:
                                self._push_episodes_by_season(group_id, episodes_only, which=w)
                else: self._push_single_item(group_items[0])
                # 每组推完只需让出一点时间，别让同批后续剧集多等 2 秒
                time.sleep(0.2)
            except Exception as e: pass

    def _seen_in_library(self, item_id, which=1) -> bool:
        """这条 item 是否已经记过账（记账方法在 NotificationBot 上）。"""
        try:
            n = self.notifier
            return bool(item_id and n is not None and n._lib_seen(item_id, which=which))
        except Exception:
            return False

    def _push_episodes_by_season(self, series_id, episodes, which=1):
        """按季拆分推送：不同季不混成「S00E00-E99」，每季一条自己的集号范围。"""
        by_season = defaultdict(list)
        for e in (episodes or []):
            if not e or not e.get("Id"):
                continue
            by_season[e.get("ParentIndexNumber")].append(e)
        def _sea_key(x):
            try:
                return int(x)
            except Exception:
                return -1
        for sea in sorted(by_season, key=_sea_key):
            self._push_episode_group(series_id, by_season[sea], which=which)

    def _check_fresh_episodes(self, series_id, which=1):
        host, key = _emby_conn(which)
        admin_id = get_admin_id(which)
        if not admin_id or not host: return []
        try:
            url = f"{host}/emby/Users/{admin_id}/Items"
            params = { "ParentId": series_id, "Recursive": "true", "IncludeItemTypes": "Episode", "Limit": 1000, "SortBy": "DateCreated", "SortOrder": "Descending", "Fields": "DateCreated,Name,ParentIndexNumber,IndexNumber,Size,Path,SeriesName,SeriesId,Type,RunTimeTicks", "api_key": key }
            res = requests.get(url, params=params, timeout=10)
            if res.status_code != 200: return []
            items = res.json().get("Items", [])
            if not items: return []
            fresh_list = []; last_time = None
            for i, item in enumerate(items):
                curr_time = self._parse_emby_time(item.get("DateCreated"))
                if not curr_time: 
                    if i == 0: fresh_list.append(item)
                    break
                if i == 0: fresh_list.append(item); last_time = curr_time
                else:
                    delta = abs((last_time - curr_time).total_seconds())
                    if delta <= 120: fresh_list.append(item); last_time = curr_time 
                    else: break 
            if int(which or 1) == 2:
                for it in fresh_list:
                    if isinstance(it, dict): it["_Which"] = 2
            return fresh_list
        except Exception as e: return []

    def _parse_emby_time(self, date_str):
        if not date_str: return None
        try:
            clean_str = date_str.replace('Z', '')[:26]
            if '.' in clean_str: return datetime.datetime.strptime(clean_str, "%Y-%m-%dT%H:%M:%S.%f")
            else: return datetime.datetime.strptime(clean_str, "%Y-%m-%dT%H:%M:%S")
        except: return None

    def _push_episode_group(self, series_id, episodes, which=1):
        host, key = _emby_conn(which)
        admin_id = get_admin_id(which)
        series_info = {}
        
        try:
            url = f"{host}/emby/Users/{admin_id}/Items/{series_id}?api_key={key}"
            res = requests.get(url, timeout=10)
            if res.status_code == 200: series_info = res.json()
        except: pass
        if not series_info: series_info = episodes[0]

        series_name = series_info.get('Name', '未知剧集')

        try:
            for ep in episodes:
                s_idx = ep.get('ParentIndexNumber'); e_idx = ep.get('IndexNumber')
                if s_idx is None or e_idx is None: continue
                res = query_db("SELECT id FROM gap_records WHERE series_id=? AND season_number=? AND episode_number=? AND status=2", (series_id, s_idx, e_idx))
                if res:
                    query_db("DELETE FROM gap_records WHERE id=?", (res[0]['id'],))
                    bus.publish("notify.gap_cleared", {"s_idx": s_idx, "e_idx": e_idx, "series_name": series_name, "size": ep.get("Size"), "item_id": ep.get("Id")})
        except Exception as e: pass

        st_tmdb = series_info.get("ProviderIds", {}).get("Tmdb")
        if st_tmdb: self._auto_finish_request(st_tmdb)
        if int(which or 1) == 2:
            for ep in episodes:
                if isinstance(ep, dict) and not ep.get("_Which"):
                    ep["_Which"] = 2
        # 入库链路同步执行：以前 bus.publish 每条通知开一个线程，多部剧同时入库会
        # 并发抢 Emby 详情/海报 + 并发写 library_seen + 并发传图，正是「海报取不到 /
        # database is locked / Bot 变慢」的放大器。这里在通知线程内串行推完再记账。
        payload = {"series_id": series_id, "episodes": episodes,
                   "series_info": series_info, "_Which": int(which or 1)}
        try:
            if self.notifier is not None:
                self.notifier.on_library_new_episode(payload)
        except Exception as e:
            logger.warning(f"[入库通知] 推送异常: {e}")

    def _push_single_item(self, item):
        w = _item_which(item)
        host, key = _emby_conn(w)
        admin_id = get_admin_id(w)
        try:
            # 必须走 /Users/{admin}/Items/{id}；旧的 /emby/Items/{id} 是 404，
            # 之前一直靠 except 吞掉，等于永远拿不到详情（Size/简介/画质全缺）。
            if admin_id:
                url = f"{host}/emby/Users/{admin_id}/Items/{item['Id']}?api_key={key}"
            else:
                url = f"{host}/emby/Items/{item['Id']}?api_key={key}"
            res = requests.get(url, timeout=10)
            if res.status_code == 200:
                item = res.json()
                if w == 2: item["_Which"] = 2
            else:
                logger.warning(f"[入库通知] 取单条详情失败 {item.get('Id')} HTTP {res.status_code}")
        except Exception as e:
            logger.warning(f"[入库通知] 取单条详情失败 {item.get('Id')}: {type(e).__name__}")
        tmdb_id = item.get("ProviderIds", {}).get("Tmdb")
        if tmdb_id: self._auto_finish_request(tmdb_id)
        try:
            if self.notifier is not None:
                self.notifier.on_library_new_item(item)
        except Exception as e:
            logger.warning(f"[入库通知] 推送异常 {item.get('Name')}: {e}")

    def _scheduler_loop(self):
        while self.running:
            try:
                now = datetime.datetime.now()
                # 定时注册：每 5 秒算一次，到点/名额满自动关闭并播报（不依赖任务对象，重启也算得准）
                try:
                    bot_user.tick_timing(self.notifier)
                except Exception as e:
                    logger.warning(f"[定时注册] tick 失败: {e}")
                if now.minute != self.last_check_min:
                    self.last_check_min = now.minute
                    if now.hour == 9 and now.minute == 0:
                        self._check_user_expiration()
                        # 日报已改用观影报告插件的定时任务，此处注释掉避免重复发送
                        # bus.publish("notify.daily_report")
                if now.minute % 10 == 0 and now.minute != self.last_sync_min:
                    self.last_sync_min = now.minute
                    self._sync_pending_requests()
                # 库扫描已挪到独立的 _library_scan_loop 线程：
                # 这个循环里 tick_timing 带网络请求，某圈耗时跨过时间点就会整段漏扫
                time.sleep(5)
            except: time.sleep(60)

    def _sync_pending_requests(self):
        try:
            rows = query_db("SELECT tmdb_id, media_type, season FROM media_requests WHERE status IN (1, 4)")
            if not rows: return
            for w in _whichs():
                host, key = _emby_conn(w)
                if not host or not key: continue
                admin_id = get_admin_id(w)
                if not admin_id: continue
                for r in rows:
                    try:
                        tid = r['tmdb_id']; mtype = r['media_type']; sn = r['season']
                        type_filter = "Movie" if mtype == "movie" else "Series"
                        url = f"{host}/emby/Users/{admin_id}/Items?AnyProviderIdEquals=tmdb.{tid}&IncludeItemTypes={type_filter}&Recursive=true&api_key={key}"
                        res = requests.get(url, timeout=5).json()
                        if res.get("Items"):
                            if mtype == "movie": query_db("UPDATE media_requests SET status = 2, updated_at = CURRENT_TIMESTAMP WHERE tmdb_id = ?", (tid,))
                            else:
                                sid = res["Items"][0]["Id"]
                                s_res = requests.get(f"{host}/emby/Shows/{sid}/Seasons?api_key={key}&UserId={admin_id}", timeout=5).json()
                                local_seasons = [s.get("IndexNumber") for s in s_res.get("Items", [])]
                                if sn in local_seasons: query_db("UPDATE media_requests SET status = 2, updated_at = CURRENT_TIMESTAMP WHERE tmdb_id = ? AND season = ?", (tid, sn))
                    except Exception:
                        pass
                    time.sleep(0.5)
        except Exception as e: pass

    def _check_user_expiration(self):
        # 🔥 修复：原实现向 Policy 接口只 POST {"IsDisabled": true}，
        # Emby 是覆盖式写入，会把其余策略字段一并清空。改为整份回写。
        try:
            admin_ops.disable_expired()
        except Exception as e:
            logger.warning(f"[到期清扫] 执行失败: {e}")


def _mp_on() -> bool:
    """是否配了 MoviePilot。没配就按「手动上片」流程给按钮，不摆无效的推送按钮。"""
    return bool(str(cfg.get("moviepilot_url") or "").strip() and str(cfg.get("moviepilot_token") or "").strip())


_LIB_TABLE_READY = False


def _ensure_lib_table():
    """library_seen 表兜底自建 + 老库平滑升级。

    init_db() 在启动时建表，但 query_db 遇到「表不存在」是静默返回 None 的，
    那样扫描会永远以为「一条都没记过」→ 每次都只建基线、永不推送。
    这里自己确保一次，失败也不抛。

    附加列（size / path / series_* / season / episode）是为了做条目级追踪：
    只记 item_id 只能判断「有没有」，记了 size/path 才能判断「同一个条目换过源」。
    """
    global _LIB_TABLE_READY
    if _LIB_TABLE_READY:
        return
    try:
        with DB_WRITE_LOCK:
            c = sqlite3.connect(DB_PATH, timeout=30)
            try:
                c.execute(
                    "CREATE TABLE IF NOT EXISTS library_seen ("
                    "item_id TEXT PRIMARY KEY, item_type TEXT, name TEXT, "
                    "date_created TEXT, source TEXT, seen_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
                for col, ddl in (
                    ("size", "INTEGER DEFAULT 0"),
                    ("path", "TEXT"),
                    ("series_id", "TEXT"),
                    ("series_name", "TEXT"),
                    ("season", "INTEGER DEFAULT 0"),
                    ("episode", "INTEGER DEFAULT 0"),
                ):
                    try:
                        c.execute(f"ALTER TABLE library_seen ADD COLUMN {col} {ddl}")
                    except Exception:
                        pass
                c.execute(
                    "CREATE TABLE IF NOT EXISTS library_scan_state ("
                    "k TEXT PRIMARY KEY, v TEXT, updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)"
                )
                c.commit()
            finally:
                c.close()
        _LIB_TABLE_READY = True
    except Exception as e:
        logger.warning(f"[库扫描] 建表失败: {e}")


class _ChatTaskDispatcher:
    """按会话串行、跨会话并行的 Bot 任务调度器。

    解决的问题：
    - 旧实现用固定 6 线程池 + 普通 Lock 串行同一会话：6 个慢请求就堵住整只 Bot；
      而且同一用户连发两条时，任务进池顺序和执行顺序不保证，后一条可能先抢到锁，
      导致「回复错位 / 待输入状态被上一条覆盖」。
    - 现在按 chat_id 维护 FIFO 队列，每个会话同一时刻只跑一个任务（消息与按钮共用
      同一队列，所以「先发文字再点按钮」严格按到达顺序处理）；不同会话完全并行。
    - 队列内记录等待/执行耗时与积压量，轮询线程按积压水位做背压（暂停拉取新 update，
      让 Telegram 侧保留未确认更新），从而不丢指令、不无限吃内存。
    """

    def __init__(self, max_workers: int = 48, name_prefix: str = "bot-msg",
                 slow_wait: float = 1.0, slow_run: float = 2.0):
        self._name = name_prefix
        self._slow_wait = float(slow_wait)
        self._slow_run = float(slow_run)
        self._exec = ThreadPoolExecutor(max_workers=max(2, int(max_workers)),
                                        thread_name_prefix=name_prefix)
        self._guard = threading.Lock()
        self._queues = {}      # cid -> deque[(fn, kind, enq_ts, meta)]
        self._active = set()   # cid 已有一条任务在池里（运行或排队）
        self._closed = False
        self._pending = 0
        self._submitted = 0
        self._completed = 0
        self._failed = 0
        self._max_pending = 0
        self._wait_sum = 0.0
        self._wait_max = 0.0
        self._run_sum = 0.0
        self._run_max = 0.0

    @property
    def pending(self) -> int:
        with self._guard:
            return self._pending

    def is_busy(self, cid) -> bool:
        key = str(cid)
        with self._guard:
            return key in self._active or bool(self._queues.get(key))

    def snapshot(self) -> dict:
        with self._guard:
            return {
                "pending": self._pending, "max_pending": self._max_pending,
                "submitted": self._submitted, "completed": self._completed,
                "failed": self._failed,
                "wait_avg": (self._wait_sum / self._completed) if self._completed else 0.0,
                "wait_max": self._wait_max,
                "run_avg": (self._run_sum / self._completed) if self._completed else 0.0,
                "run_max": self._run_max,
                "active_chats": len(self._active),
            }

    def submit(self, cid, fn, kind: str = "task", meta: dict = None) -> bool:
        key = str(cid)
        item = (fn, kind, time.time(), meta or {})
        with self._guard:
            if self._closed:
                return False
            q = self._queues.get(key)
            if q is None:
                q = deque()
                self._queues[key] = q
            q.append(item)
            self._pending += 1
            self._submitted += 1
            if self._pending > self._max_pending:
                self._max_pending = self._pending
            if key in self._active:
                return True
            self._active.add(key)
            self._schedule_head_locked(key)
        return True

    def _schedule_head_locked(self, key):
        q = self._queues.get(key)
        if not q:
            self._active.discard(key)
            self._queues.pop(key, None)
            return
        fn, kind, enq_ts, meta = q[0]
        try:
            self._exec.submit(self._run, key, fn, kind, enq_ts, meta)
        except Exception as e:
            logger.warning(f"[Bot队列] 调度失败 cid={key} kind={kind}: {_safe_err(e)}")
            q.popleft()
            self._pending = max(0, self._pending - 1)
            self._failed += 1
            self._active.discard(key)
            if q:
                self._active.add(key)
                self._schedule_head_locked(key)
            else:
                self._queues.pop(key, None)

    def _run(self, key, fn, kind, enq_ts, meta):
        t0 = time.time()
        err = None
        try:
            fn()
        except Exception as e:
            err = e
            logger.warning(f"[Bot队列] 任务异常 cid={key} kind={kind}: {_safe_err(e)}")
        finally:
            t1 = time.time()
            wait = max(0.0, t0 - enq_ts)
            run = max(0.0, t1 - t0)
            with self._guard:
                q = self._queues.get(key)
                if q:
                    q.popleft()
                self._pending = max(0, self._pending - 1)
                self._completed += 1
                if err is not None:
                    self._failed += 1
                self._wait_sum += wait
                self._run_sum += run
                if wait > self._wait_max:
                    self._wait_max = wait
                if run > self._run_max:
                    self._run_max = run
                if q:
                    self._schedule_head_locked(key)
                else:
                    self._queues.pop(key, None)
                    self._active.discard(key)
            if wait >= self._slow_wait or run >= self._slow_run:
                _mtxt = ""
                try:
                    _mtxt = str((meta or {}).get("text") or (meta or {}).get("data") or "")[:36]
                except Exception:
                    pass
                logger.info(f"[Bot队列] cid={key} {kind} 等待 {wait:.2f}s 处理 {run:.2f}s {_mtxt!r}")

    def shutdown(self, wait: bool = False):
        with self._guard:
            self._closed = True
            self._queues.clear()
            self._active.clear()
            self._pending = 0
        try:
            self._exec.shutdown(wait=wait, cancel_futures=True)
        except Exception:
            try:
                self._exec.shutdown(wait=wait)
            except Exception:
                pass


class NotificationBot:
    def __init__(self):
        self.running = False
        self.poll_thread = None
        self.offset = 0
        self.user_cache = {}
        self.ip_cache = {} 
        self.wecom_token = None
        self.wecom_token_expires = 0
        self.delete_cache = {}
        # 会话级调度器：同一会话 FIFO 串行（消息与按钮共用一条队），不同会话并行
        self._dispatcher = None
        self._backlog_high = 1500
        self._backlog_warn_at = 0.0
        self._worker_count = 48
        
        bus.subscribe("notify.library.new_episode", self.on_library_new_episode)
        bus.subscribe("notify.library.new_item", self.on_library_new_item)
        bus.subscribe("notify.gap_cleared", self.on_gap_cleared)
        bus.subscribe("notify.playback.start", lambda data: self.on_playback_event(data, "start"))
        bus.subscribe("notify.playback.stop", lambda data: self.on_playback_event(data, "stop"))
        bus.subscribe("notify.user.login", self.on_user_login)
        bus.subscribe("notify.item.deleted", self.on_item_deleted)
        bus.subscribe("notify.daily_report", self.on_daily_report)
        bus.subscribe("notify.risk.alert", self.on_risk_alert)

    def _is_muted(self, user_id, event_type):
        if not user_id: return False
        try:
            res = query_db("SELECT 1 FROM notify_mutes WHERE user_id = ? AND event_type = ?", (user_id, event_type))
            return bool(res)
        except:
            return False

    def start(self):
        if self.running: return
        if not cfg.get("tg_bot_token") and not cfg.get("wecom_corpid"): return
        # 出网前先装线路池补丁：部分机房（香港等）系统 DNS 会把 api.telegram.org
        # 污染成假 IP（实测 104.244.46.9 / 2a03:2880:...），只有走 DoH + 直连 IP
        # 才能通。之前这个补丁定义了却没人调用，一切换机器就全量 ConnectionError。
        try:
            tgnet.install()
        except Exception as e:
            logger.warning(f"[Bot网络] 线路池补丁安装失败: {e}")
        self.running = True
        self._set_commands()
        self._set_wecom_menu() 
        if cfg.get("tg_bot_token"):
            # 并发度可配置：默认 48 个交互工作线程，足够覆盖几百用户同时发指令的场景；
            # 若主机内存紧张可调小，无需改代码。
            try:
                _workers = int(cfg.get("bot_worker_threads") or 48)
            except Exception:
                _workers = 48
            _workers = max(4, min(128, _workers))
            try:
                _high = int(cfg.get("bot_backlog_high") or 1500)
            except Exception:
                _high = 1500
            self._worker_count = _workers
            self._backlog_high = max(100, _high)
            if self._dispatcher is None:
                self._dispatcher = _ChatTaskDispatcher(
                    max_workers=_workers, name_prefix="bot-msg",
                    slow_wait=1.0, slow_run=2.0,
                )
            # 消息处理从轮询线程拆出来：查库/请求 Emby/发 Telegram 偶发变慢时，
            # 轮询线程仍能持续收 update，不会整只 bot 停顿。
            self.poll_thread = threading.Thread(target=self._polling_loop, daemon=True, name="bot-poll")
            self.poll_thread.start()
            # 双门禁：建表 + 全量登记现有用户（已绑定与未绑定的都登记）+ 启动后台巡检
            try:
                from app.services import user_gate as _ug
                _ug.on_bot_start(self)
            except Exception as _e:
                logger.warning(f"[门禁] 启动初始化失败: {_e}")
            _t = str(cfg.get("tg_bot_token") or "")
            logger.info(f"🤖 Notification Bot Started（轮询线程已启动，{_workers} 并发工作线程，"
                        f"背压水位 {self._backlog_high}，token 尾号 …{_t[-4:]}）")
        else:
            logger.warning("⚠️ Notification Bot：未配置 tg_bot_token，TG 轮询线程未启动")

    # ---------- 会话任务投递 ----------

    def _submit_message(self, text, cid, platform="tg", frm=None, meta=None):
        """把一条消息投进该用户的会话队列：同会话按到达顺序执行，跨会话并行。"""
        d = self._dispatcher
        if d is None:
            self._process_queued_message(text, cid, platform, frm, meta)
            return True
        return d.submit(str(cid), lambda: self._process_queued_message(text, cid, platform, frm, meta),
                        kind="msg", meta={"text": str(text)[:24]})

    def _submit_callback(self, cq):
        """把一次按钮回调投进该用户的会话队列（与消息同队，保证点击与输入先后一致）。

        若该用户/系统当前已有积压，先异步应答 callback 防止客户端转圈超时；
        空闲时由业务层带 toast 文案应答。
        """
        cid = str(((cq.get("message") or {}).get("chat") or {}).get("id")
                  or (cq.get("from") or {}).get("id") or "")
        if not cid:
            return False
        d = self._dispatcher
        if d is None:
            try:
                self._handle_callback(cq)
            except Exception as e:
                logger.warning(f"[Bot按钮] 处理异常: {_safe_err(e)}")
            return True
        try:
            if d.is_busy(cid) or d.pending >= 8:
                cq = dict(cq)
                cq["_pre_acked"] = True
                bot_user._answer_cb_query_async(cq.get("id"), "")
        except Exception:
            pass
        return d.submit(str(cid), lambda: self._process_queued_callback(cq),
                        kind="cb", meta={"data": str(cq.get("data") or "")[:30]})

    def _process_queued_message(self, text, cid, platform, frm=None, meta=None):
        try:
            bot_user.reset_thread_ctx()
            if frm:
                bot_user.set_tg_from(frm)
                # TG 用户名/昵称刷新放到工作线程做，轮询线程只负责收消息
                bot_user.touch_tg_profile(cid, frm)
            # 群聊 / 回复上下文：定向赠予 /kk 靠它识别 chat.type 与被回复者
            bot_user.set_tg_msg(meta or {})
        except Exception:
            pass
        t0 = time.time()
        try:
            self._handle_message(text, cid, platform)
        except Exception as e:
            logger.warning(f"[Bot收信] 处理异常 cid={cid}: {_safe_err(e)}")
            try:
                self.send_message(cid, "❌ 处理消息时出错了，请稍后再试或发 /start。", platform=platform)
            except Exception:
                pass
        finally:
            # 线程会被下一个用户复用：必须清干净会话级上下文，避免串号
            try:
                bot_user.reset_thread_ctx()
            except Exception:
                pass
        dt = time.time() - t0
        if dt >= 1.5:
            logger.info(f"[Bot耗时] cid={cid} 处理 {dt:.2f}s cmd={_log_cmd_hint(text)!r} len={len(str(text or ''))}")

    def _process_queued_callback(self, cq):
        try:
            bot_user.reset_thread_ctx()
        except Exception:
            pass
        t0 = time.time()
        try:
            self._handle_callback(cq)
        except Exception as e:
            logger.warning(f"[Bot按钮] 处理异常: {_safe_err(e)}")
        finally:
            try:
                bot_user.reset_thread_ctx()
            except Exception:
                pass
        dt = time.time() - t0
        if dt >= 2.0:
            logger.info(f"[Bot耗时] 按钮 {dt:.2f}s data={str(cq.get('data') or '')[:30]!r}")

    def _wait_for_backlog(self):
        """背压：积压达到水位时暂停拉取新 update（update 留存在 Telegram 侧，不丢）。"""
        high = int(getattr(self, "_backlog_high", 1500) or 1500)
        while self.running and self._dispatcher is not None and self._dispatcher.pending >= high:
            now = time.time()
            if now - getattr(self, "_backlog_warn_at", 0.0) >= 5.0:
                self._backlog_warn_at = now
                logger.warning(f"[Bot背压] 待处理任务 {self._dispatcher.pending} ≥ {high}，"
                               f"暂停拉取新消息等待消费（快照 {self._dispatcher.snapshot()}）")
            time.sleep(0.05)

    def stop(self):
        self.running = False
        if self._dispatcher is not None:
            self._dispatcher.shutdown(wait=False)
            self._dispatcher = None

    def on_risk_alert(self, data):
        uid = data.get("user_id", "")
        username = data.get("username", "未知")
        current = data.get("current", 0)
        limit = data.get("limit", 0)
        devices_info = data.get("devices_info", "未知设备")
        
        msg = (f"🚨 <b>【风控预警】 账号并发越界</b>\n\n"
               f"👤 <b>涉事用户：</b>{username}\n"
               f"📈 <b>当前并发：</b>{current} / 额度 {limit}\n"
               f"📱 <b>违规设备：</b>\n{devices_info}\n\n"
               f"⚠️ <i>天眼系统已记录，请立即进行处置！</i>")
        
        keyboard = {"inline_keyboard": []}
        if uid:
            keyboard["inline_keyboard"].append([{"text": "🚫 立即封禁此违规账号", "callback_data": f"risk_ban_{uid}"}])
            
        admin_url = cfg.get("pulse_url") or cfg.get_main_public_url()
        if admin_url:
            risk_url = f"{admin_url.rstrip('/')}/risk"
            keyboard["inline_keyboard"].append([{"text": "🛡️ 前往风控大盘拔网线", "url": risk_url}])
            
        self.send_message("sys_notify", msg, reply_markup=keyboard if keyboard["inline_keyboard"] else None, platform="all")

        try:
            add_sys_notification(
                notify_type="risk",
                title=f"🚨 并发越界: {username}",
                message=f"当前并发 {current} / 额度 {limit}，请立即处理！",
                action_url="/risk"
            )
        except Exception as e:
            logger.error(f"写入风控通知失败: {e}")

    # ==========================================================
    # 通知渠道：管理员私聊 / TG 频道(群) / 企业微信
    # ==========================================================

    def _cfg_json_list(self, key) -> list:
        """读一个存成 JSON 字符串的列表配置，脏数据一律当空处理。"""
        raw = cfg.get(key)
        if not raw:
            return []
        if isinstance(raw, (list, tuple)):
            return list(raw)
        try:
            val = json.loads(str(raw))
            return val if isinstance(val, list) else []
        except Exception:
            logger.warning(f"[通知] 配置 {key} 不是合法 JSON，已忽略")
            return []

    def library_channels(self) -> list:
        """入库通知发到哪些渠道：只认 tg_channel / wecom / dingtalk。

        「tg_bot」是历史配置项，含义是「用 tg_bot_token 发管理员私聊」。现在
        tg_bot_token 是给会员用命令的新 bot，运营通知发过去等于把用户私聊刷满，
        所以这里直接过滤掉 —— 老配置留着也不会再走那条路。
        """
        chans = [str(x).strip() for x in self._cfg_json_list("library_notify_channels")]
        chans = [c for c in chans if c.lower() != "tg_bot"]
        return chans or ["tg_channel"]

    def channel_targets(self, kind="library_new") -> list:
        """频道列表里命中的收件人：启用中、有 chat_id、类型匹配。"""
        out = []
        kind = str(kind or "library_new").strip().lower()
        for row in self._cfg_json_list("notify_channels"):
            if not isinstance(row, dict):
                continue
            if str(row.get("enabled", 1)).strip().lower() in ("0", "false", "off", "no"):
                continue
            cid = str(row.get("chat_id") or "").strip()
            if not cid:
                continue
            types = [str(t).strip().lower() for t in (row.get("notify_types") or [])]
            if types and kind not in types and "all" not in types:
                continue
            out.append({"chat_id": cid, "name": row.get("name") or cid})
        return out

    def _img_bytes(self, src):
        """BytesIO / bytes / 网址 统一成 bytes，方便一次取回多处复用。"""
        if src is None:
            return None
        if isinstance(src, (bytes, bytearray)):
            return bytes(src)
        if isinstance(src, str):
            try:
                res = requests.get(
                    src,
                    proxies=self._get_proxies() if "tmdb" in src.lower() else None,
                    headers={"User-Agent": "Mozilla/5.0"},
                    timeout=10,
                )
                return res.content if res.status_code == 200 else None
            except Exception:
                return None
        try:
            return src.read()
        except Exception:
            return None

    def send_library(self, caption, photo_io=None, reply_markup=None, kind="library_new", wecom_photo_io=None):
        """入库类通知的唯一出口：一份正文、同一瞬间发给所有目标。

        投递目标 = 「通知频道」列表里勾了这类内容的 chat（频道 / 群 / 管理员私聊），
        统一用 channel_bot_token（旧 bot）发。tg_bot_token 是会员命令用的新 bot，
        这里绝不碰 —— 那一路发出去就是把用户的私聊刷满，也不是它该干的事。

        每个目标单独一个线程，并用 Barrier 对齐起跑。原来 for 循环顺序发，
        第 3 个目标会比第 1 个晚好几秒（每条都要传图），看起来就是
        「旧 bot 和频道消息不同步」。

        photo_io 传 None 就发纯文字；图片只下载一次，多个收件人复用同一份字节。
        返回 (全部送达, (成功数, 错误列表))。
        """
        chans = self.library_channels()
        img = self._img_bytes(photo_io) if photo_io is not None else None
        wimg = self._img_bytes(wecom_photo_io) if photo_io is not None else None
        if img is None:
            wimg = None
        elif wimg is None:
            wimg = img

        targets = self.channel_targets(kind) if "tg_channel" in chans else []
        token = (cfg.get("channel_bot_token") or "").strip()
        n, errs = 0, []

        if targets and not token:
            # 没有旧 bot 就宁可不发：退回主 bot 等于把入库通知塞进会员 bot 的私聊
            msg = "未配置 channel_bot_token（旧 bot），入库通知未发送"
            logger.warning(f"[入库通知] {msg}")
            errs.append(msg)
        elif targets:
            barrier = threading.Barrier(len(targets))
            box = {}

            def _one(t):
                try:
                    barrier.wait(timeout=10)   # 等所有目标就位，同一瞬间起跑
                except Exception:
                    pass
                t0 = time.time()
                try:
                    ok, err = self.send_to_channel(t["chat_id"], caption, img, reply_markup)
                except Exception as e:
                    ok, err = False, f"{type(e).__name__}: {e}"
                box[t["chat_id"]] = (ok, err, time.time() - t0)

            ths = [threading.Thread(target=_one, args=(t,), daemon=True) for t in targets]
            for th in ths:
                th.start()
            for th in ths:
                th.join()   # 等所有目标落地，上层才知道有没有漏发

            for t in targets:
                ok, err, cost = box.get(t["chat_id"], (False, "未执行", 0.0))
                name = t.get("name") or t["chat_id"]
                if ok:
                    n += 1
                    logger.info(f"[入库通知] {name} ok {cost:.1f}s")
                else:
                    errs.append(f"{name}: {err}")
                    logger.warning(f"[入库通知] {name} 失败 {cost:.1f}s: {err}")
        else:
            logger.warning(f"[入库通知] 没有命中任何投递目标（kind={kind}）")

        # 企业微信：勾了才发，且只在真配了 corp 时走；跟 TG 互不影响
        if "wecom" in [str(c).strip().lower() for c in chans] and cfg.get("wecom_corpid"):
            try:
                if wimg:
                    self.send_photo("sys_notify", wimg, caption, reply_markup=reply_markup,
                                    platform="wecom", wecom_photo_io=wimg)
                else:
                    self.send_message("sys_notify", caption, reply_markup=reply_markup,
                                      platform="wecom")
            except Exception as e:
                logger.warning(f"[入库通知] 企业微信异常: {e}")

        # 钉钉：勾了才发。钉钉失败不能影响 TG，单独吞掉
        if "dingtalk" in [str(c).strip().lower() for c in chans]:
            try:
                from app.services import dingtalk
                if dingtalk.enabled():
                    r = dingtalk.send("茉莉Emby · 入库通知", caption)
                    if not r.get("ok"):
                        logger.warning(f"[入库通知] 钉钉发送失败: {r.get('message')}")
            except Exception as e:
                logger.warning(f"[入库通知] 钉钉异常: {e}")
        return (n > 0 and not errs), (n, errs)

    # ==========================================================
    # 频道发送（可换 bot）：主 bot 不在频道里时，用 channel_bot_token 代发
    # ==========================================================

    def _channel_token(self) -> str:
        return (cfg.get("channel_bot_token") or "").strip() or (cfg.get("tg_bot_token") or "").strip()

    def send_to_channel(self, chat_id, caption, img_bytes=None, reply_markup=None, _retry=0) -> tuple:
        """直接打 Telegram API 发到指定频道，返回 (ok, 错误描述)。

        不走 send_photo/send_message：那两个固定用主 token，且把所有异常吞掉，
        频道发不出去时完全没有痕迹。
        撞到 429 时按 Telegram 给的 retry_after 等一轮再发（全推时会用到）。
        """
        token = self._channel_token()
        if not token:
            return False, "没有可用的 bot token"
        api = f"https://api.telegram.org/bot{token}"
        proxies = self._get_proxies()
        try:
            if img_bytes:
                data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
                if reply_markup:
                    data["reply_markup"] = json.dumps(reply_markup)
                r = requests.post(
                    f"{api}/sendPhoto", data=data,
                    files={"photo": ("image.jpg", io.BytesIO(img_bytes), "image/jpeg")},
                    proxies=proxies, timeout=25,
                )
                if r.status_code == 200:
                    return True, ""
                if r.status_code == 429 and _retry < 3:
                    time.sleep(self._retry_after(r))
                    return self.send_to_channel(chat_id, caption, img_bytes, reply_markup, _retry + 1)
                # 图片失败（尺寸/格式）时退回纯文字，别因为海报丢了通知
                try:
                    desc = r.json().get("description") or f"HTTP {r.status_code}"
                except Exception:
                    desc = f"HTTP {r.status_code}"
                ok, err2 = self.send_to_channel(chat_id, caption, None, reply_markup)
                return (True, f"图片失败({desc})，已改发文字") if ok else (False, f"{desc} / {err2}")

            data = {"chat_id": str(chat_id), "text": caption, "parse_mode": "HTML",
                    "disable_web_page_preview": True}
            if reply_markup:
                data["reply_markup"] = json.dumps(reply_markup)
            r = requests.post(f"{api}/sendMessage", json=data, proxies=proxies, timeout=20)
            if r.status_code == 200:
                return True, ""
            if r.status_code == 429 and _retry < 3:
                time.sleep(self._retry_after(r))
                return self.send_to_channel(chat_id, caption, None, reply_markup, _retry + 1)
            try:
                return False, r.json().get("description") or f"HTTP {r.status_code}"
            except Exception:
                return False, f"HTTP {r.status_code}"
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)[:120]}"

    @staticmethod
    def _retry_after(resp, default=5) -> int:
        """取 Telegram 429 里的 retry_after，夹到 1~60 秒。"""
        try:
            wait = int((resp.json().get("parameters") or {}).get("retry_after") or default)
        except Exception:
            wait = default
        return min(max(wait, 1), 60)

    def on_gap_cleared(self, data):
        if not cfg.get("enable_library_notify"): return
        s_idx = data["s_idx"]; e_idx = data["e_idx"]
        series_name = data.get("series_name", "未知剧集")
        # 残卷补全也是入库通知的一种，跟单条/多集/追剧一样统一带文件大小；
        # 上游事件里没带 Size 时回查一次条目详情兜底。
        size_raw = data.get("size")
        if not size_raw and data.get("item_id"):
            with _use_which(_item_which(data)):
                size_raw = (self._lib_detail(data.get("item_id")) or {}).get("Size")
        size_s = self._fmt_size(size_raw)
        lines = [f"🎉 <b>残卷补全成功！</b>", "",
                 f"📺 剧集已入库：<b>《{series_name}》 S{str(s_idx).zfill(2)}E{str(e_idx).zfill(2)}</b>"]
        lines.append(f"📦 {size_s}" if size_s else "📦 大小未提供")
        lines += ["✅ 状态：缺集工单已自动核销闭环",
                  "<i>拼图已圆满，强迫症得到治愈。</i>"]
        self.send_library("\n".join(lines), kind="episode")

    def on_library_new_episode(self, data):
        if not cfg.get("enable_library_notify"): return
        w = _item_which(data)
        series_id = data["series_id"]; episodes = data["episodes"]; series_info = data["series_info"]

        if not episodes:
            return
        # 先把字段补齐，后面去重/记账都按同一份结构走
        eps_all = []
        for ep in episodes:
            e = dict(ep or {})
            if w == 2 and not e.get("_Which"):
                e["_Which"] = 2
            if not e.get("SeriesId"):
                e["SeriesId"] = series_id
            if not e.get("SeriesName"):
                e["SeriesName"] = series_info.get("Name") or ""
            if not e.get("Type"):
                e["Type"] = "Episode"
            eps_all.append(e)
        # 去重兜底：同一集只推一次（webhook 重复触发 / 扫描与 webhook 撞车都靠这里拦住）；
        # 再加一层跨实例去重：两台 Emby 都入库同一集时，只推先到的那一台。
        eps = [e for e in eps_all
               if not (e.get("Id") and (self._lib_seen(e.get("Id"), which=w)
                                        or self._lib_dup_other_server(e, which=w)))]
        _ok_ids = set(id(x) for x in eps)
        dups = [e for e in eps_all if id(e) not in _ok_ids and e.get("Id")]
        if not eps:
            # 这几集已由另一台 Emby 推过：记到本台账上，避免后续 webhook/扫描反复重查
            if dups:
                try:
                    self._lib_book_many(dups, "dup", which=w)
                except Exception:
                    pass
            return
        # 按剧集 ID 记账：扫描线程只看 Movie/Series，记了它就不会为同一个剧再推一遍
        self._lib_mark(series_id, "Series", series_info.get("Name", ""),
                       series_info.get("DateCreated", ""), "webhook", which=w)
        # 文案统一走 _push_library_entry：webhook 和 10 分钟兜底扫描共用一套模板。
        # 以前 webhook 自己拼一段「📺 新入库 剧集…」，扫描拼另一段「🎉 新番收容…」，
        # 同一条入库在频道里会出现两种格式、两个时间点，看着就是「消息不同步」。
        try:
            pushed = self._push_library_entry(eps[0], "new", group=eps)
        except Exception as e:
            logger.warning(f"[入库通知] webhook 推送失败: {e}")
            return
        # 推成功才逐集记账：webhook 已经把这几集推过，下一轮库扫描就不会把同一批
        # 再推一遍（以前只记了剧集 ID，扫描按单集查不到，整批重复推送+重复写库）。
        try:
            ok_all = pushed[0] if isinstance(pushed, tuple) else bool(pushed)
            if ok_all:
                self._lib_book_many(eps + dups, "webhook", which=w)
        except Exception as e:
            logger.warning(f"[入库通知] webhook 记账失败: {e}")

    def on_library_new_item(self, item):
        if not cfg.get("enable_library_notify"): return
        w = _item_which(item)
        # 已记过账的同一片源重复 webhook 直接跳过，不再重复推频道
        if item.get("Id"):
            if self._lib_seen(item.get("Id"), which=w):
                return
            # 两台 Emby 都入库同一部片时只推先到的那一台，另一台记 dup 不再推送
            if self._lib_dup_other_server(item, which=w):
                try:
                    self._lib_book(item, "dup", which=w)
                except Exception:
                    pass
                return
        # 推成功再记账：推失败不记账，下次真正补推时不会丢
        pushed = None
        try:
            pushed = self._push_library_entry(item, "new")
        except Exception as e:
            logger.warning(f"[入库通知] webhook 推送失败 {item.get('Name')}: {e}")
            return
        try:
            ok_all = pushed[0] if isinstance(pushed, tuple) else bool(pushed)
            if ok_all:
                self._lib_book(item, "webhook", which=w)
        except Exception as e:
            logger.warning(f"[入库通知] webhook 记账失败 {item.get('Name')}: {e}")

    # ==========================================================
    # 库扫描兜底：不依赖 Emby Webhook，定时比对库里有没有新东西
    # ==========================================================

    # ---- 条目级追踪（Movie / Episode）----
    # 只扫 Movie / Series 是行不通的：Emby 的 Series 只有「建剧时间」，一部在播剧
    # 更新第 21 集时 Series.DateCreated 一动不动，靠它永远发现不了新集。
    _SCAN_TYPES = "Movie,Episode"
    _SCAN_FIELDS = ("DateCreated,Path,Size,SeriesId,SeriesName,ParentIndexNumber,"
                    "IndexNumber,ProductionYear,CommunityRating,RunTimeTicks,Genres")

    def _lib_state(self, k, default=""):
        try:
            rows = query_db("SELECT v FROM library_scan_state WHERE k = ? LIMIT 1", (k,))
            return (rows[0]["v"] if rows else default) or default
        except Exception:
            return default

    def _lib_set_state(self, k, v):
        try:
            query_db(
                "INSERT INTO library_scan_state (k, v, updated_at) VALUES (?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=CURRENT_TIMESTAMP",
                (k, str(v)),
            )
        except Exception as e:
            logger.warning(f"[库扫描] 状态写入失败 {k}: {e}")

    def _lib_row(self, item_id, which=None):
        """取某条目已记账的那一行（含 size / path，用来判「换源」）。"""
        if not item_id: return None
        _ensure_lib_table()
        w = which if which in (1, 2) else _src_which()
        try:
            rows = query_db(
                "SELECT item_id, size, path FROM library_seen WHERE item_id = ? LIMIT 1",
                (_lib_key(item_id, w),))
            return rows[0] if rows else None
        except Exception:
            return None

    def _lib_seen(self, item_id, which=None) -> bool:
        return self._lib_row(item_id, which) is not None

    def _lib_dup_other_server(self, it, which=None) -> bool:
        """跨 Emby 实例的内容级去重。

        library_seen 主键是「实例:item_id」，两台 Emby 各自抓同一部剧时 item id 不同、
        剧集 id 也不同，只按 item_id 查重会各推一遍，频道里同一集就重复出现。
        这里按「剧名 + 季 + 集」（电影按片名）在 24 小时窗口内看另一台是否已推过。
        """
        w = which if which in (1, 2) else _item_which(it)
        cur_key = _lib_key(it.get("Id"), w)
        try:
            itype = str(it.get("Type") or "")
            if itype == "Episode":
                s, e = it.get("ParentIndexNumber"), it.get("IndexNumber")
                name = str(it.get("SeriesName") or "").strip()
                if not name or s is None or e is None:
                    return False
                row = query_db(
                    "SELECT item_id FROM library_seen WHERE item_type='Episode'"
                    " AND TRIM(series_name)=? AND season=? AND episode=? AND item_id<>?"
                    " AND seen_at >= datetime('now', '-24 hours') LIMIT 1",
                    (name, int(s), int(e), cur_key), one=True)
                return bool(row)
            if itype == "Movie":
                name = str(it.get("Name") or "").strip()
                if not name:
                    return False
                row = query_db(
                    "SELECT item_id FROM library_seen WHERE item_type='Movie'"
                    " AND TRIM(name)=? AND item_id<>?"
                    " AND seen_at >= datetime('now', '-24 hours') LIMIT 1",
                    (name, cur_key), one=True)
                return bool(row)
        except Exception:
            return False
        return False

    def _lib_mark(self, item_id, item_type="", name="", date_created="", source="scan",
                  size=None, path=None, series_id=None, series_name=None,
                  season=None, episode=None, which=None):
        if not item_id: return
        _ensure_lib_table()
        w = which if which in (1, 2) else _src_which()
        try:
            query_db(
                "INSERT INTO library_seen (item_id, item_type, name, date_created, source,"
                " size, path, series_id, series_name, season, episode)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(item_id) DO UPDATE SET"
                " item_type=excluded.item_type, name=excluded.name,"
                " date_created=excluded.date_created, source=excluded.source,"
                " size=COALESCE(excluded.size, library_seen.size),"
                " path=COALESCE(excluded.path, library_seen.path),"
                " series_id=COALESCE(excluded.series_id, library_seen.series_id),"
                " series_name=COALESCE(excluded.series_name, library_seen.series_name),"
                " season=COALESCE(excluded.season, library_seen.season),"
                " episode=COALESCE(excluded.episode, library_seen.episode)",
                (_lib_key(item_id, w), str(item_type or ""), str(name or ""),
                 str(date_created or ""), source,
                 (int(size) if size else None), (path or None), (series_id or None),
                 (series_name or None),
                 (int(season) if season is not None else None),
                 (int(episode) if episode is not None else None)),
            )
        except Exception as e:
            logger.warning(f"[库扫描] 记账失败 {item_id}: {e}")

    def _lib_book(self, it, source="scan", which=None):
        """把一条 Emby 条目连同指纹一起记账。"""
        w = which if which in (1, 2) else _item_which(it)
        size = it.get("Size")
        if not size:
            # 列表/webhook 没带 Size 时用详情兜底，别把「记了几次都没有大小」写进表
            try:
                size = self._item_size(it) or None
            except Exception:
                size = None
        self._lib_mark(
            it.get("Id"), it.get("Type", ""), it.get("Name", ""), it.get("DateCreated", ""),
            source, size=size, path=it.get("Path"),
            series_id=it.get("SeriesId"), series_name=it.get("SeriesName"),
            season=it.get("ParentIndexNumber"), episode=it.get("IndexNumber"),
            which=w,
        )

    def _lib_book_many(self, items, source="baseline", which=None):
        """批量记账（一次事务）。建基线时一次几千条，逐条开会话要几分钟。"""
        if not items: return
        _ensure_lib_table()
        fill_size = len(items) <= 50
        rows = []
        for it in items:
            if not it.get("Id"):
                continue
            w = which if which in (1, 2) else _item_which(it)
            if fill_size and not it.get("Size"):
                # 推送批次里个别条目列表没带 Size：用详情兜底并回写，
                # 否则记账 size 为 NULL，后面换源判定和补推都会失真。
                try:
                    _sz = self._item_size(it) or 0
                    if _sz:
                        it["Size"] = _sz
                except Exception:
                    pass
            rows.append((
                _lib_key(it["Id"], w), str(it.get("Type") or ""), str(it.get("Name") or ""),
                str(it.get("DateCreated") or ""), source,
                (int(it.get("Size")) if it.get("Size") else None),
                (it.get("Path") or None), (it.get("SeriesId") or None),
                (it.get("SeriesName") or None),
                it.get("ParentIndexNumber"), it.get("IndexNumber"),
            ))
        if not rows: return
        try:
            with DB_WRITE_LOCK:
                c = sqlite3.connect(DB_PATH, timeout=30.0)
                try:
                    c.executemany(
                        "INSERT INTO library_seen (item_id, item_type, name, date_created, source,"
                        " size, path, series_id, series_name, season, episode)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(item_id) DO UPDATE SET"
                        " item_type=excluded.item_type, name=excluded.name,"
                        " date_created=excluded.date_created, source=excluded.source,"
                        " size=COALESCE(excluded.size, library_seen.size),"
                        " path=COALESCE(excluded.path, library_seen.path),"
                        " series_id=COALESCE(excluded.series_id, library_seen.series_id),"
                        " series_name=COALESCE(excluded.series_name, library_seen.series_name),"
                        " season=COALESCE(excluded.season, library_seen.season),"
                        " episode=COALESCE(excluded.episode, library_seen.episode)",
                        rows,
                    )
                    c.commit()
                finally:
                    c.close()
        except Exception as e:
            logger.warning(f"[库扫描] 批量记账失败({len(rows)}条): {e}")

    def _fetch_recent_items(self, limit=0, which=1):
        """分页拉 Emby 的 Movie / Episode（条目级）。拿不到返回 None。

        为什么是 Episode 而不是 Series：Episode 是文件级条目，新增一集、换一个源
        都会产生独立记录，这是唯一能看见「古乐风华录 S01E21 刚入库」的口径。
        """
        host, key = _emby_conn(which)
        admin_id = get_admin_id(which)
        if not host or not key or not admin_id:
            return None
        out, start, page, failed = [], 0, 1000, False
        while True:
            try:
                r = requests.get(
                    f"{host}/emby/Users/{admin_id}/Items",
                    params={
                        "SortBy": "DateCreated", "SortOrder": "Descending",
                        "IncludeItemTypes": self._SCAN_TYPES, "Recursive": "true",
                        "Fields": self._SCAN_FIELDS,
                        "Limit": page, "StartIndex": start, "api_key": key,
                    },
                    proxies=self._get_proxies(), timeout=40,
                )
            except Exception as e:
                logger.warning(f"[库扫描] 拉取失败: {type(e).__name__}: {str(e)[:120]}")
                failed = True
                break
            if r.status_code != 200:
                logger.warning(f"[库扫描] Emby 返回 HTTP {r.status_code}")
                failed = True
                break
            batch = r.json().get("Items", [])
            out.extend(batch)
            if len(batch) < page:
                break
            start += page
            if limit and len(out) >= limit:
                break
            # 只看最近 5000 条：库里有 16 万条，全量翻页既慢又没意义，
            # 会变的永远是最近这一批
            if len(out) >= 5000:
                break
        if not out and failed:
            return None
        if int(which or 1) == 2:
            for it in out:
                if isinstance(it, dict):
                    it["_Which"] = 2
        return out[:limit] if limit else out

    @staticmethod
    def _fmt_size(n):
        try:
            n = float(n or 0)
        except Exception:
            return ""
        if n <= 0:
            return ""
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024:
                return f"{int(n)} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
            n /= 1024
        return f"{n:.1f} TB"

    def _item_size(self, it, retry=1) -> int:
        """统一取条目文件大小：条目自带 Size 缺失时按 id 详情兜底。

        Webhook 的事件体和剧集分页接口不一定都带 Size，分场景各自判会导致
        同一套通知模板有的有 📦、有的没有。所有场景都走这一个入口。

        刚入库那一两秒，Emby 的列表/详情里 Size 可能还没落库（同一批里常
        出现「这条有大小、那条空」）；空值做一次短重试，避免通知因为瞬时
        没拿到 Size 就整行缺少 📦。
        """
        if not it:
            return 0
        try:
            n = int(float(it.get("Size") or 0))
        except Exception:
            n = 0
        if n > 0:
            return n
        iid = it.get("Id")
        if not iid:
            return 0
        w = _item_which(it)
        tries = max(0, int(retry or 0))
        for attempt in range(max(1, int(retry or 0)) + 1):
            try:
                if attempt:
                    # 重试要绕过缓存，否则还是拿到上一次的空结果
                    cache = getattr(self, "_lib_detail_cache", None)
                    if cache:
                        try: cache.pop(_lib_key(iid, w), None)
                        except Exception: pass
                # 必须按条目自己的来源台取详情：追新条目与常规条目 Id 可能撞号，
                # 用错台会拿到别的条目/空 Size（通知里「大小未提供」、记账 size=None）。
                prev_w = _set_src_which(_item_which(it))
                try:
                    det = self._lib_detail(iid) or {}
                finally:
                    _set_src_which(prev_w)
                got = int(float(det.get("Size") or 0))
            except Exception:
                got = 0
            if got > 0:
                return got
            if attempt < tries:
                time.sleep(0.7)
        return 0

    @staticmethod
    def _size_line(size_s, old_s="", mode="new") -> str:
        """大小展示行：有数据就显示数值，没数据也留占位，不静默省掉。"""
        if size_s:
            if mode == "update" and old_s:
                return f"📦 {old_s} → <b>{size_s}</b>"
            return f"📦 {size_s}"
        if mode == "update" and old_s:
            return f"📦 {old_s} → 新大小待回填"
        return "📦 大小未提供"

    def _lib_title(self, it) -> str:
        """日志用的短标题：《剧名》S01E21 集名 / 《电影名》。"""
        if it.get("Type") == "Episode":
            series = it.get("SeriesName") or "未知剧集"
            s, e = it.get("ParentIndexNumber"), it.get("IndexNumber")
            tag = ""
            if s is not None and e is not None:
                tag = f" S{int(s):02d}E{int(e):02d}"
            ep_name = (it.get("Name") or "").strip()
            # 单集名常是「Episode 21」这种占位，没必要重复贴
            if ep_name and not ep_name.lower().startswith("episode") and not ep_name.startswith("第"):
                tag += f" {ep_name}"
            return f"《{series}》{tag}"
        return f"《{it.get('Name') or '未知'}》"

    # ---------- 入库通知文案：技术信息提取 ----------

    # 题材 → 大类。Emby 的 Genres 是「动画 / 奇幻 / 古装」这类题材，
    # 用户想看的是「这部属于什么类」，所以先按题材归类，再按 Type 兜底。
    _KIND_RULES = (
        ("动漫", ("动画", "动漫", "anime", "国漫", "日漫")),
        ("综艺", ("综艺", "真人秀", "脱口秀", "访谈", "选秀", "晚会", "talk show")),
        ("纪录片", ("纪录片", "documentary", "记录片", "纪实")),
        ("儿童", ("儿童", "少儿", "亲子", "kids", "family")),
    )

    # 路径兜底：Emby 里题材没刮到（新番刚入库还没洗干净元数据）时，
    # 靠媒体库目录名判断，比如 /media/动漫/仙逆/... 必然是动漫
    _PATH_KIND_HINTS = (
        ("动漫", ("动漫", "动画", "anime", "番剧", "国漫")),
        ("综艺", ("综艺", "真人秀", "variety")),
        ("纪录片", ("纪录片", "documentary")),
        ("儿童", ("少儿", "儿童", "kids")),
    )

    @classmethod
    def _lib_kind(cls, info, series_info=None):
        """判断这条入库属于什么类：动漫 / 电影 / 剧集 / 综艺 / 纪录片 / 儿童。

        依据优先级：剧集级题材 > 条目题材 > 路径目录名 > 条目 Type。
        单集的 Genres 常常是空的（题材挂在剧集上），所以要把剧集详情传进来。
        """
        info = info or {}
        series_info = series_info or {}
        genres = []
        for src in (series_info, info):
            for g in (src.get("Genres") or []):
                genres.append(str(g))
        txt = " ".join(genres).lower()

        # 电影永远是「电影」，题材再怎么写也不该被归成动漫
        if (info.get("Type") or "") == "Movie":
            if any(k in txt for k in cls._KIND_RULES[3][1]):
                return "儿童"
            return "电影"

        for label, keys in cls._KIND_RULES:
            if any(k.lower() in txt for k in keys):
                return label

        path = str(series_info.get("Path") or info.get("Path") or "").lower()
        for label, keys in cls._PATH_KIND_HINTS:
            if any(k in path for k in keys):
                return label

        return "剧集" if (info.get("Type") in ("Episode", "Series", "Season")) else ""

    @staticmethod
    def _lib_genres(info, series_info=None, limit=3):
        """题材标签，如「奇幻 / 冒险 / 古装」；剧集级优先，条目级补充。"""
        out, seen = [], set()
        for src in (series_info or {}, info or {}):
            for g in (src.get("Genres") or []):
                s = str(g).strip()
                if s and s not in seen:
                    seen.add(s)
                    out.append(s)
        return " / ".join(out[:limit])

    _QUALITY_SRC = (("remux", "REMUX"), ("blu-ray", "BluRay"), ("bluray", "BluRay"),
                    ("web-dl", "WEB-DL"), ("webdl", "WEB-DL"), ("web-rip", "WEBRip"),
                    ("webrip", "WEBRip"), ("hdtv", "HDTV"), ("dvdrip", "DVDRip"))

    @staticmethod
    def _fmt_rating(v):
        """7.3 → 7.3；8.646 → 8.646；没有就给空串。"""
        try:
            return f"{float(v):.3f}".rstrip("0").rstrip(".")
        except Exception:
            return str(v or "").strip()

    @staticmethod
    def _plain(text, limit=200):
        """Emby 的 Overview 自带 HTML 标签，清干净再转义，免得 TG 解析失败。"""
        s = re.sub(r"<[^>]+>", "", str(text or ""))
        s = re.sub(r"\s+", " ", s).strip()
        if limit and len(s) > limit:
            s = s[:limit].rstrip("，,。.、；;：: ") + "..."
        return html.escape(s) if s else ""

    @staticmethod
    def _clip_caption(text, limit=1000):
        """sendPhoto 的图注上限是 1024 字符（UTF-16），超了整条会发不出去。"""
        if len(text) <= limit:
            return text
        return text[:limit - 3].rstrip() + "..."

    def _lib_tech(self, it):
        """从文件名 / 媒体流里抠「REMUX 1080p」和「AVC」。

        优先读文件名：国内站点做种名几乎都写了 1080p.BluRay.REMUX.H.264，
        这样不用为每条通知再打一次详情接口；文件名没写才回落到 MediaSources。
        """
        low = str(it.get("Path") or "").lower()
        ms = (it.get("MediaSources") or [{}])[0] or {}
        vs = next((s for s in (ms.get("MediaStreams") or [])
                   if str(s.get("Type")).lower() == "video"), {}) or {}

        src = ""
        for token, label in self._QUALITY_SRC:
            if token in low:
                src = label
                break

        res = ""
        for token in ("2160p", "1080p", "720p", "480p"):
            if token in low:
                res = token
                break
        if not res:
            h = int(vs.get("Height") or 0)
            res = ("2160p" if h >= 2000 else "1080p" if h >= 1000
                   else "720p" if h >= 700 else ("480p" if h else ""))
        quality = " ".join(x for x in (src, res) if x)

        codec = ""
        if any(t in low for t in ("h.265", "hevc", "x265")):
            codec = "HEVC"
        elif any(t in low for t in ("h.264", "avc", "x264")):
            codec = "AVC"
        elif "av1" in low:
            codec = "AV1"
        if not codec:
            raw = str(vs.get("Codec") or "").lower()
            codec = {"h264": "AVC", "hevc": "HEVC", "av1": "AV1",
                     "vp9": "VP9", "mpeg2video": "MPEG2"}.get(raw, raw.upper())
        return quality, codec

    def _lib_detail(self, item_id):
        """取单条的完整详情（简介 / 媒体流），带进程内缓存。

        扫描窗口 5000 条，若把 MediaSources 一起拉回来，响应体能涨到几十 MB；
        所以只在真要发通知时按 id 补一次详情。
        """
        if not item_id:
            return {}
        cache = getattr(self, "_lib_detail_cache", None)
        if cache is None:
            cache = self._lib_detail_cache = {}
        w = _src_which()
        cache_key = _lib_key(item_id, w)
        if cache_key in cache:
            return cache[cache_key]
        if len(cache) > 500:
            cache.clear()
        host, api_key = _emby_conn(w)
        admin_id = get_admin_id(w)
        out = {}
        if host and api_key and admin_id:
            for _attempt in range(2):
                try:
                    r = requests.get(f"{host}/emby/Users/{admin_id}/Items/{item_id}",
                                     params={"api_key": api_key},
                                     proxies=self._get_proxies(), timeout=15)
                    if r.status_code == 200:
                        out = r.json() or {}
                        break
                    if r.status_code not in (429, 500, 502, 503, 504):
                        break
                except Exception as e:
                    if _attempt == 0:
                        time.sleep(0.4)
                        continue
                    logger.warning(f"[入库通知] 取详情失败 {item_id}: {type(e).__name__}")
        # 失败/空结果不缓存：刚入库时 Emby 可能还没把 Size/图片 tag 落库，
        # 缓存空值会让这条在整个扫描周期里一直缺大小、缺封面。
        if out:
            cache[cache_key] = out
        return out

    @staticmethod
    def _ep_range(nums):
        """[1..20] → E01-E20；[1,3,5] → E01、E03、E05。"""
        vals = sorted({int(n) for n in nums if n is not None})
        if not vals:
            return ""
        if len(vals) == 1:
            return f"E{vals[0]:02d}"
        runs, start, prev = [], vals[0], vals[0]
        for n in vals[1:]:
            if n == prev + 1:
                prev = n
                continue
            runs.append((start, prev))
            start = prev = n
        runs.append((start, prev))
        return "、".join(f"E{a:02d}-E{b:02d}" if b > a else f"E{a:02d}" for a, b in runs)

    def _lib_caption_single(self, it, mode="new", old_size=0) -> str:
        """单条入库 / 换源的文案。"""
        is_ep = it.get("Type") == "Episode"
        info = dict(it)
        for k, v in (self._lib_detail(it.get("Id")) or {}).items():
            if v not in (None, "", [], {}):
                info[k] = v
        # 单集的题材/类型挂在剧集上，得单独取一次剧集详情
        series_info = self._lib_detail(it.get("SeriesId")) if is_ep else {}

        quality, codec = self._lib_tech(info)
        rating = self._fmt_rating(info.get("CommunityRating"))
        year = info.get("ProductionYear") or (series_info.get("ProductionYear") if is_ep else "") or ""
        size_s = self._fmt_size(self._item_size(info) or self._item_size(it))
        old_s = self._fmt_size(old_size)
        overview = self._plain(info.get("Overview"), 200)
        if not overview and is_ep:
            # 单集没写简介时，用所属剧集的简介兜底
            overview = self._plain((series_info or {}).get("Overview"), 200)

        # 类型：动漫 / 电影 / 剧集 / 综艺 / 纪录片 / 儿童
        kind = self._lib_kind(info, series_info)
        genres = self._lib_genres(info, series_info)

        if is_ep:
            icon = {"动漫": "🌸", "综艺": "🎤", "纪录片": "🎥", "儿童": "🧸"}.get(kind, "📺")
            series = info.get("SeriesName") or it.get("SeriesName") or "未知剧集"
            s, e = it.get("ParentIndexNumber"), it.get("IndexNumber")
            tag = f" S{int(s):02d}E{int(e):02d}" if (s is not None and e is not None) else ""
            ep_name = (it.get("Name") or "").strip()
            if ep_name and not ep_name.lower().startswith("episode") and not ep_name.startswith("第"):
                tag += f" {ep_name}"
            title = f"{series}{tag}"
        else:
            icon = {"动漫": "🌸", "综艺": "🎤", "纪录片": "🎥", "儿童": "🧸"}.get(kind, "🎬")
            title = str(info.get("Name") or it.get("Name") or "未知")

        if mode == "update":
            head = "🔄 <b>片源焕新完成！</b>\n\n旧瓶装新酒，这次更香了 (๑•̀ㅂ•́)و✧"
            tail = "♻️ 已替换为新片源，画质更上一层楼"
            done = "💾 替换完成！"
        else:
            head = "💖 <b>新的宝藏已入库！</b>\n\n快去发现吧！(ﾉ◕ヮ◕)ﾉ*:・ﾟ✧"
            tail = "又多了一部可以追的番~ ✨" if is_ep else "又多了一部可以看的电影~ ✨"
            done = "💾 入库完成！"

        lines = [head, "", f"{icon} {html.escape(title)}"]
        # 类型行：动漫 / 电影 / 剧集 / 综艺 / 纪录片 + 题材标签（如「奇幻 / 冒险」）
        kind_txt = " / ".join(x for x in (kind, genres) if x)
        if kind_txt:
            lines.append(f"🏷️ {html.escape(kind_txt)}")
        tech = []
        if quality:
            tech.append(f"🎬 {quality}")
        if rating:
            tech.append(f"⭐ {rating} 分")
        if tech:
            lines.append(" | ".join(tech))
        meta = []
        if year:
            meta.append(f"📅 {year}")
        if codec:
            meta.append(f"🎬 {codec}")
        if meta:
            lines.append(" | ".join(meta))
        if it.get("Type") in ("Series", "Season") and not size_s:
            lines.append("📦 剧集条目：大小按单集统计")
        else:
            lines.append(self._size_line(size_s, old_s, mode))
        if overview:
            lines.append(f"📖 {overview}")
        lines += ["", done,
                  f"⏱️ {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}",
                  "", tail]
        return self._clip_caption("\n".join(lines))

    def _lib_caption_group(self, eps) -> str:
        """同一部剧这一轮进来多集时，合成一条「S01E01-E20 (共20集)」。"""
        first = eps[0]
        detail = self._lib_detail(first.get("SeriesId")) or {}
        info = dict(first)
        for k, v in (self._lib_detail(first.get("Id")) or {}).items():
            if v not in (None, "", [], {}):
                info[k] = v
        # 剧集级的简介 / 评分 / 年份更权威：单集常常没写简介
        for k in ("Overview", "CommunityRating", "ProductionYear", "Name"):
            if detail.get(k) not in (None, "", [], {}):
                info[k] = detail[k]

        series = detail.get("Name") or first.get("SeriesName") or "未知剧集"
        season = first.get("ParentIndexNumber")
        rng = self._ep_range([e.get("IndexNumber") for e in eps])
        se = f"S{int(season):02d}" if season is not None else ""
        total = sum(self._item_size(e) for e in eps)

        quality, codec = self._lib_tech(info)
        rating = self._fmt_rating(info.get("CommunityRating"))
        year = info.get("ProductionYear") or ""
        overview = self._plain(info.get("Overview"), 180)
        kind = self._lib_kind(info, detail)
        genres = self._lib_genres(info, detail)

        lines = ["🎉 <b>叮咚~ 新番收容成功！</b>", "",
                 "仓库又进新货了呢！快来看看是什么宝藏！✨", "",
                 f"📺 <b>新番收容：《{html.escape(str(series))}》{se}{rng} (共{len(eps)}集)</b>"]
        kind_txt = " / ".join(x for x in (kind, genres) if x)
        if kind_txt:
            lines.append(f"🏷️ {html.escape(kind_txt)}")
        # 汇总行只放分辨率（样例口径），片源码放哪家留给单条通知说
        res_only = quality.split()[-1] if quality else ""
        row1 = []
        if res_only:
            row1.append(f"画质：{res_only}")
        if rating:
            row1.append(f"⭐ 初始星级：{rating} 分")
        if row1:
            lines.append(" " + " | ".join(row1))
        row2 = []
        if year:
            row2.append(f"📅 {year}")
        if codec:
            row2.append(f"🎬 {codec}")
        if row2:
            lines.append(" | ".join(row2))
        total_s = self._fmt_size(total)
        lines.append(f"📦 共 {total_s}" if total_s else "📦 大小未提供")
        if overview:
            lines += ["📖 世界观情报：", f"> {overview}"]
        lines += ["", "📡 入库档案生成中...", "",
                  "💾 收容状态：100% 捕获成功！",
                  f"⏱️ 捕获时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}",
                  "", "粮仓已扩充，今天也是被喜欢的事物包围的一天喵~ 🐾"]
        return self._clip_caption("\n".join(lines))

    def _push_library_entry(self, it, mode="new", old_size=0, group=None):
        """推一条入库 / 更新通知。mode: new | update。

        group 传多集列表时合成一条汇总，避免同一部剧一次进 20 集就刷 20 条。
        """
        eps = [x for x in (group or []) if x]
        base = eps[0] if eps else (it or {})
        w = _item_which(base) or _item_which(it)
        prev_w = _set_src_which(w)
        try:
            if len(eps) > 1:
                caption = self._lib_caption_group(eps)
                poster_id = eps[0].get("SeriesId") or eps[0].get("Id")
                kind = "episode"
            else:
                caption = self._lib_caption_single(it, mode, old_size)
                is_ep = it.get("Type") == "Episode"
                poster_id = it.get("SeriesId") if is_ep else it.get("Id")
                kind = "episode" if is_ep else "movie"

            # 海报取所属剧集：单集自身一般没有 Primary 图。多级回退见 _lib_poster_pair
            src = dict(eps[0] if eps else it or {})
            if w == 2 and not src.get("_Which"):
                src["_Which"] = 2
            for k in ("Type", "SeriesId", "Id", "SeriesPrimaryImageTag", "ParentBackdropItemId"):
                if not src.get(k) and (it or {}).get(k):
                    src[k] = it.get(k)
            primary_io, backdrop_io = self._lib_poster_pair(src) if poster_id else (None, None)
            img_io = primary_io or backdrop_io
        finally:
            _set_src_which(prev_w)
        if img_io is None and poster_id:
            # 重试后仍取不到封面：宁可发纯文字，也不把外站通用兜底图当成这部的海报
            # （2026-12-20 上游 502 期间整批通知全挂同一张通用图，用户看到「海报不对」）
            logger.warning(f"[入库通知] 封面未取到，改发纯文字: {poster_id}")
        # 不挂「立即播放」按钮：按钮 URL 带公网地址，发到频道等于公开入口
        bot_ok, chan = self.send_library(
            caption,
            img_io,
            wecom_photo_io=backdrop_io or primary_io,
            kind=kind,
        )
        # send_library 返回 (全部送达, (成功数, 错误列表))；这里拆开一起往上传，
        # 上层要能区分「全到了」和「只到了一部分」——之前只传 int，上层按二元组解包
        # 直接抛 TypeError，被记成 scan-error，下一轮又当新条目重推，等于重复轰炸。
        try:
            chan_ok, chan_errs = (chan or (0, []))[0], (chan or (0, []))[1]
        except Exception:
            chan_ok, chan_errs = 0, [f"send_library 返回异常: {chan!r}"]

        # 追剧订阅：只私聊订了这部剧的人，跟群广播互不影响
        try:
            from app.routers.watch import notify_watchers
            n = notify_watchers(eps or [it], mode, bot=self)
            if n:
                logger.info(f"[追剧提醒] {self._lib_title(it)} → {n} 位订阅者")
        except Exception as e:
            logger.warning(f"[追剧提醒] 异常: {e}")
        return bot_ok, chan_ok, chan_errs

    @staticmethod
    def _lib_bootstrap_cutoff() -> str:
        """首次切到条目级追踪时的补推窗口：只补最近 15 分钟，更早的只记账。

        库里有十几万条，若按「今天 0 点」补推，一次能喷几百条把频道刷穿。
        服务器本地时间按东八区硬转 UTC，与 Emby 的 DateCreated 对齐。
        """
        t = datetime.datetime.now() - datetime.timedelta(minutes=15)
        return (t - datetime.timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%S")

    def library_probe_sig(self):
        """问一句「最近入库这一批有没有变化」，供热探针用，不写库。

        返回最近 N 条（默认 20）的 "Id|DateCreated|Size|Path" 指纹拼接；
        拿不到返回 None（调用方保持上一轮的签名，不会因为一次网络抖动
        就去跑全量）。

        原来只取最新 1 条的 Id|DateCreated：新集能看见，但同一条目换源 /
        洗版时 DateCreated 不变、排序也不变，探针永远发现不了，只能等
        10 分钟全量扫。把最近一批的 Size/Path 也纳入指纹后，近期换源
        也能在下一个探针周期被立即触发。

        追新配了就连两台一起看，指纹按台分段拼接；单台取不到不拖垮另一台。
        """
        ws = _whichs()
        blocks = []
        for w in ws:
            host, key = _emby_conn(w)
            admin_id = get_admin_id(w)
            if not host or not key or not admin_id:
                continue
            try:
                pwin = max(1, int(cfg.get("library_probe_window") or 20))
            except Exception:
                pwin = 20
            try:
                r = requests.get(
                    f"{host}/emby/Users/{admin_id}/Items",
                    params={
                        "SortBy": "DateCreated", "SortOrder": "Descending",
                        "IncludeItemTypes": self._SCAN_TYPES, "Recursive": "true",
                        "Fields": "DateCreated,Size,Path", "Limit": pwin, "api_key": key,
                    },
                    proxies=self._get_proxies(), timeout=12,
                )
                if r.status_code != 200:
                    continue
                items = (r.json() or {}).get("Items") or []
                if not items:
                    continue
                parts = []
                for it in items:
                    parts.append(
                        f"{it.get('Id')}|{it.get('DateCreated') or ''}|"
                        f"{it.get('Size') or 0}|{it.get('Path') or ''}"
                    )
                blocks.append(("~".join(parts)) if len(ws) == 1
                              else (f"[{_which_cn(w)}]" + "~".join(parts)))
            except Exception:
                continue
        if not blocks:
            return None
        return "||".join(blocks)

    def scan_library_new(self, window: int = 0) -> dict:
        """比对库里的 Movie / Episode，没见过的推「新入库」，文件换过的推「资源已更新」。

        判定口径：
        - 表里没有这条 item_id                  → 新入库
        - 表里有，但 Size 变了（>5MB 且 >1%）   → 资源已更新（滤掉 .strm 探测抖动）
        - 表里有，但 Path 变了                  → 资源已更新（同一集换了片源）
        - 首次切换口径时只补推当天，更早的只记账，避免整库刷屏

        window>0 时只拉最近这么多条（探针触发用，800 条够覆盖一次入库高峰），
        省掉每次 5 页 5000 条的拉取时间。

        追新配了会按台分别比对（library_seen 键以 '2:' 前缀与常规隔离），
        汇总各台结果返回。
        """
        if not cfg.get("enable_library_notify"):
            return {"skipped": "入库通知未开启"}
        _ensure_lib_table()
        self._lib_detail_cache = {}  # 每轮重取详情，别拿上一轮的旧简介/旧大小
        ws = _whichs()
        if len(ws) == 1:
            return self._scan_library_new_one(1, window)
        agg = {"checked": 0, "notified": 0, "new": 0, "updated": 0, "overflow": 0}
        skipped = []
        for w in ws:
            try:
                r = self._scan_library_new_one(w, window)
            except Exception as e:
                logger.warning(f"[库扫描] {_which_cn(w)}实例异常: {type(e).__name__}: {e}")
                continue
            if r.get("skipped"):
                skipped.append(f"{_which_cn(w)}: {r['skipped']}")
                continue
            for k in ("checked", "notified", "new", "updated", "overflow"):
                agg[k] += int(r.get(k, 0) or 0)
        if len(skipped) == len(ws):
            return {"skipped": "；".join(skipped)}
        return agg

    def _scan_library_new_one(self, which: int = 1, window: int = 0) -> dict:
        try:
            limit = int(cfg.get("library_scan_limit") or 0)
        except Exception:
            limit = 0
        # limit<=0 表示不限：一次涌入多少条就推多少条
        want = 0 if limit <= 0 else max(limit, 200) * 3
        if window and window > 0:
            want = max(int(window), int(want or 0))
        items = self._fetch_recent_items(want, which=which)
        if items is None:
            return {"skipped": "拿不到库数据（检查 EMBY_HOST / API Key / 管理员账号）"}
        tag = f"{_which_cn(which)} " if which == 2 else ""
        logger.info(f"[库扫描] {tag}拉到 {len(items)} 条，开始比对")

        # 老库里只有 Series 记账、一条 Episode 都没有：这种状态要先做一次条目级基线，
        # 否则整个库的几千集会被当成「新入库」一次性刷屏。
        state_key = "ep_bootstrap" if which == 1 else "ep_bootstrap:2"
        try:
            if which == 2:
                ep_seen = query_db(
                    "SELECT COUNT(*) AS c FROM library_seen WHERE item_type = 'Episode' AND item_id LIKE '2:%'")[0]["c"]
            else:
                ep_seen = query_db(
                    "SELECT COUNT(*) AS c FROM library_seen WHERE item_type = 'Episode' AND item_id NOT LIKE '2:%'")[0]["c"]
        except Exception:
            ep_seen = 0
        bootstrap = ep_seen == 0 or self._lib_state(state_key) != "done"
        cutoff = self._lib_bootstrap_cutoff() if bootstrap else ""

        # 一次性把记账表载进内存：逐条查库在 5000 条窗口下要开 5000 次连接，慢得离谱。
        # source='scan-error' 的行不放进 known —— 上一轮推送失败的条目要当成「没推过」
        # 再试一次，否则记了账就永远不会重发，这正是「有些入库一直没通知」的来源。
        known = {}
        try:
            for r in query_db("SELECT item_id, size, path, source FROM library_seen"):
                if str(r["source"] or "") == "scan-error":
                    continue
                kid = str(r["item_id"])
                is2 = kid.startswith("2:")
                if which == 2:
                    if not is2:
                        continue
                    kid = kid[2:]
                elif is2:
                    continue
                known[kid] = (int(r["size"] or 0), (r["path"] or ""))
        except Exception as e:
            logger.warning(f"[库扫描] 读取记账表失败: {e}")

        new_items, upd_items, base_items = [], [], []
        for it in items:
            iid = it.get("Id")
            if not iid:
                continue
            hit = known.get(str(iid))
            if hit is None:
                if bootstrap and (it.get("DateCreated") or "") < cutoff:
                    base_items.append(it)
                    continue
                new_items.append(it)
                continue
            old_size = hit[0]
            old_path = hit[1].strip()
            new_size = int(it.get("Size") or 0)
            new_path = (it.get("Path") or "").strip()
            changed = False
            if old_size and new_size and old_size != new_size:
                diff = abs(new_size - old_size)
                if diff > 5 * 1024 * 1024 and diff / float(max(old_size, new_size)) > 0.01:
                    changed = True
            if old_path and new_path and old_path != new_path:
                changed = True
            if changed:
                upd_items.append((it, old_size))

        logger.info(f"[库扫描] {tag}比对完成：新 {len(new_items)}，更新 {len(upd_items)}，"
                    f"基线 {len(base_items)}")
        if not new_items and not upd_items:
            if base_items:
                self._lib_book_many(base_items, "baseline", which=which)
                logger.info(f"[库扫描] {tag}基线补记 {len(base_items)} 条（不推送）")
            if bootstrap:
                self._lib_set_state(state_key, "done")
            return {"checked": len(items), "notified": 0, "new": 0, "updated": 0}

        # 先把「历史条目」批量记账，再开始推；推的过程中失败也不会把这批历史当新片
        if base_items:
            self._lib_book_many(base_items, "baseline", which=which)
            logger.info(f"[库扫描] {tag}基线补记 {len(base_items)} 条（不推送）")

        try:
            gap = float(cfg.get("library_push_delay", 3))
        except Exception:
            gap = 3.0

        # 全推：多少条都发。频道约 20 条/分钟，靠间隔放慢，避免 429
        to_send = new_items if limit <= 0 else new_items[:limit]
        rest = [] if limit <= 0 else new_items[limit:]
        # 同一轮里「同一部剧的多集」合成一条：一口气进 20 集只发一条汇总，
        # 既不用刷 20 条屏，也少挨 20 次 Telegram 限流
        buckets, order = {}, []
        for it in to_send:
            if it.get("Type") == "Episode" and it.get("SeriesId"):
                key = ("s", str(it.get("SeriesId")), it.get("ParentIndexNumber"))
            else:
                key = ("i", str(it.get("Id")))
            if key not in buckets:
                buckets[key] = []
                order.append(key)
            buckets[key].append(it)

        jobs = [("new", buckets[k], 0) for k in order]
        jobs += [("update", [it], sz) for it, sz in upd_items]

        sent = 0
        for idx, (mode, payload, old_size) in enumerate(jobs):
            if idx and gap > 0:
                time.sleep(gap)
            head = payload[0]
            label = (f"{self._lib_title(head)} 等 {len(payload)} 集"
                     if len(payload) > 1 else self._lib_title(head))
            try:
                logger.info(f"[库扫描] {tag}推送 {idx + 1}/{len(jobs)} {label}")
                ok_all, chan_ok, chan_errs = self._push_library_entry(head, mode, old_size, group=payload)
                if not ok_all:
                    # 记账但不静默：这条只到了一部分收件人，日志里能查得到
                    logger.warning(
                        f"[库扫描] 部分通道未送达 {label}（送达 {chan_ok} 个，"
                        f"错误 {len(chan_errs)} 条：{'; '.join(chan_errs)[:200]}）")
                # 推成功再记账：失败留在表外，下一轮还会重试，不会静默丢通知。
                # 同一批多集合成一条事务写库，逐条 connect+commit 在批量入库时会把
                # SQLite 写锁占成连环锁（面板/机器人跟着卡）。
                self._lib_book_many(payload, "update" if mode == "update" else "scan", which=which)
                sent += len(payload)
            except Exception as e:
                logger.warning(f"[库扫描] {tag}推送失败 {label}: {e}")
                for it in payload:
                    self._lib_book(it, "scan-error", which=which)
        if rest:
            self._lib_book_many(rest, "scan-skip", which=which)

        if bootstrap:
            self._lib_set_state(state_key, "done")
        logger.info(
            f"[库扫描] {tag}排查 {len(items)} 条；新入库 {len(new_items)}（推 {len(to_send)}，"
            f"占位 {len(rest)}），资源更新 {len(upd_items)}，成功 {sent}"
        )
        return {"checked": len(items), "notified": sent, "new": len(new_items),
                "updated": len(upd_items), "overflow": len(rest)}

    def _format_ticks(self, ticks):
        if not ticks: return "00:00:00"
        try:
            total_seconds = int(int(ticks) / 10000000)
            h = total_seconds // 3600
            m = (total_seconds % 3600) // 60
            s = total_seconds % 60
            return f"{h:02}:{m:02}:{s:02}"
        except:
            return "00:00:00"

    def on_playback_event(self, data, action):
        if not cfg.get("enable_notify"): return
        try:
            w = _item_which(data)
            host, key = _emby_conn(w)
            session = data.get("Session") or data
            item = data.get("Item") or session.get("NowPlayingItem") or {}
            user = data.get("User") or session
            
            user_name = user.get("Name") or user.get("UserName") or "未知用户"
            user_id = user.get("Id") or session.get("UserId")
            
            if self._is_muted(user_id, "playback"):
                logger.info(f"🔇 [静音规则] 拦截了用户 {user_name} 的播放通知")
                return

            play_state = session.get("PlayState", {})
            playback_info = data.get("PlaybackInfo", {})
            
            pos_ticks = data.get("PlaybackPositionTicks") or data.get("PositionTicks") or playback_info.get("PositionTicks") or play_state.get("PositionTicks") or 0
            run_ticks = item.get("RunTimeTicks") or session.get("NowPlayingItem", {}).get("RunTimeTicks") or data.get("RunTimeTicks") or 0
            
            try: pos_ticks = int(pos_ticks)
            except: pos_ticks = 0
            try: run_ticks = int(run_ticks)
            except: run_ticks = 0

            target_id = item.get("Id")
            raw_type = item.get("Type", "")
            
            series_id = item.get("SeriesId") or session.get("NowPlayingItem", {}).get("SeriesId")
            
            detail_res = {}
            if target_id and user_id:
                try:
                    resp = requests.get(f"{host}/emby/Users/{user_id}/Items/{target_id}?api_key={key}", timeout=2)
                    if resp.status_code == 200:
                        detail_res = resp.json()
                        
                    if pos_ticks <= 0 and session.get("Id"):
                        sess_res = requests.get(f"{host}/emby/Sessions?api_key={key}", timeout=2).json()
                        for s in sess_res:
                            if s.get("Id") == session.get("Id"):
                                pos_ticks = int(s.get("PlayState", {}).get("PositionTicks") or 0)
                                break
                except: pass

            if run_ticks <= 0:
                run_ticks = int(detail_res.get("RunTimeTicks") or 0)

            overview_raw = detail_res.get("Overview") or item.get("Overview") or ""
            rating_raw = detail_res.get("CommunityRating") or item.get("CommunityRating")

            if not series_id:
                series_id = detail_res.get("SeriesId") or detail_res.get("ParentId")

            if raw_type == "Episode" and series_id:
                if not str(overview_raw).strip() or not rating_raw:
                    try:
                        series_res = requests.get(f"{host}/emby/Users/{user_id}/Items/{series_id}?api_key={key}", timeout=2).json()
                        if not str(overview_raw).strip():
                            overview_raw = series_res.get("Overview") or ""
                        if not rating_raw:
                            rating_raw = series_res.get("CommunityRating")
                    except: pass

            overview = re.sub(r'<[^>]+>', '', str(overview_raw)).strip()
            if not overview:
                overview = "暂无简介..."
            elif len(overview) > 150:
                overview = overview[:140] + "..."

            rating_str = f"{rating_raw}/10" if rating_raw else "无"

            title = item.get("Name") or "未知内容"
            ep_info = ""
            type_map = {"Episode": "剧集", "Movie": "电影", "Audio": "音乐", "MusicVideo": "MV", "LiveTvProgram": "直播", "TvChannel": "频道"}
            type_cn = type_map.get(raw_type, "媒体")
            
            if raw_type == "Episode" and item.get("SeriesName"): 
                idx = item.get("IndexNumber", 0); parent_idx = item.get("ParentIndexNumber", 1)
                ep_info = f" S{str(parent_idx).zfill(2)}E{str(idx).zfill(2)} {title}"
                title = f"{item.get('SeriesName')}"
            elif raw_type == "Audio" and item.get("Artists"):
                artist_str = ", ".join(item.get("Artists"))
                title = f"{title} - {artist_str}"
            
            emoji = "▶️" if action == "start" else "⏹️"; act = "开始播放" if action == "start" else "停止播放"
            ip = session.get("RemoteEndPoint") or data.get("RemoteEndPoint") or "127.0.0.1"
            loc = self._get_location(ip)
            
            if run_ticks <= 1:
                progress_str = "🟢 实时流/未知总时长"
            else:
                pct = int((pos_ticks / run_ticks) * 100)
                pct = min(max(pct, 0), 100)
                pos_str = self._format_ticks(pos_ticks)
                run_str = self._format_ticks(run_ticks)
                progress_str = f"{pos_str} / {run_str} ({pct}%)"

            client = session.get("Client") or data.get("Client") or "未知端"
            device = session.get("DeviceName") or data.get("DeviceName") or "未知设备"

            msg = (f"{emoji} <b>【{user_name}】{act} {type_cn} {title}</b>{ep_info}\n\n"
                   f"⭐ <b>评分：</b>{rating_str} ｜ 📚 <b>类型：</b>{type_cn}\n"
                   f"🔄 <b>进度：</b>{progress_str}\n"
                   f"🌐 <b>IP地址：</b>{ip} {loc}\n"
                   f"📱 <b>设备：</b>{client} {device}\n"
                   f"🕒 <b>时间：</b>{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
                   f"📝 <b>剧情：</b>{overview}")
            
            target_jump_id = target_id
            if raw_type == "Episode" and series_id: target_jump_id = series_id
            elif raw_type == "Audio" and item.get("AlbumId"): target_jump_id = item.get("AlbumId")
            
            base_url = _public_base(w)
            play_url = f"{base_url}/web/index.html#!/item?id={target_jump_id}&serverId={item.get('ServerId','')}" if base_url else "#"
            keyboard = {"inline_keyboard": [[{"text": "🔗 跳转详情", "url": play_url}]]}

            with _use_which(w):
                primary_io = self._download_emby_image(target_jump_id, 'Primary') 
                backdrop_io = self._download_emby_image(target_jump_id, 'Backdrop')
                if not primary_io and not backdrop_io:
                    primary_io = self._download_emby_image(item.get("Id"), 'Primary')
                    backdrop_io = self._download_emby_image(item.get("Id"), 'Backdrop')

            tg_img = primary_io or backdrop_io or REPORT_COVER_URL
            wecom_img = backdrop_io or primary_io or REPORT_COVER_URL
            self.send_photo("sys_notify", tg_img, msg, reply_markup=keyboard, platform="all", wecom_photo_io=wecom_img)
        except Exception as e: 
            logger.error(f"[Bot] Playback event error: {e}")

    def on_user_login(self, data):
        if not cfg.get("notify_user_login"): return
        try:
            user = data.get("User") or {}
            session = data.get("Session") or {}
            user_id = user.get("Id") or data.get("UserId")
            user_name = user.get("Name") or data.get("Title") or data.get("UserName") or "未知账号"
            
            if self._is_muted(user_id, "login"):
                logger.info(f"🔇 [静音规则] 拦截了用户 {user_name} 的登录通知")
                return

            ip = session.get("RemoteEndPoint") or data.get("RemoteEndPoint") or "127.0.0.1"
            loc = self._get_location(ip)
            client = session.get("Client") or data.get("Client") or data.get("AppName") or "未知设备"
            dev_name = session.get("DeviceName") or data.get("DeviceName") or "未知终端"
            
            msg = (f"🔐 <b>安全预警：账号登录</b>\n\n"
                   f"👤 <b>用户：</b>{user_name}\n"
                   f"🌐 <b>网络：</b>{ip} ({loc})\n"
                   f"📱 <b>设备：</b>{client} ({dev_name})\n"
                   f"🕒 <b>时间：</b>{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
            
            avatar_io = None
            if user_id:
                with _use_which(_item_which(data)):
                    avatar_io = self._download_user_image(user_id)
            fallback_img = "https://api.dicebear.com/9.x/notionists/png?seed=" + urllib.parse.quote(user_name)
            tg_img = avatar_io or fallback_img
            self.send_photo("sys_notify", tg_img, msg, platform="all", wecom_photo_io=tg_img)
        except Exception as e: logger.error(f"登录通知组装异常: {e}")

    def on_item_deleted(self, data):
        if not cfg.get("notify_item_deleted"): return
        try:
            item = data.get("Item") or data
            raw_type = item.get("Type", "")
            title = item.get("Name") or item.get("Title") or "未知资源"
            
            if raw_type == "User" or "删除了用户" in title:
                msg = (f"🗑️ <b>系统安全告警</b>\n\n"
                       f"👤 <b>事件：</b>{title}\n"
                       f"🕒 <b>时间：</b>{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}")
                self.send_message("sys_notify", msg, platform="all")
                return

            series_name = item.get("SeriesName")
            season_num = item.get("ParentIndexNumber")
            ep_num = item.get("IndexNumber")
            year = item.get("ProductionYear", "")
            item_id = str(item.get("Id", ""))
            unique_name = f"{series_name}_{season_num}_{ep_num}_{title}" if series_name else title
            
            now = time.time()
            if (item_id and item_id in self.delete_cache and (now - self.delete_cache[item_id] < 300)) or \
               (unique_name and unique_name in self.delete_cache and (now - self.delete_cache[unique_name] < 300)):
                return  
                
            if item_id: self.delete_cache[item_id] = now
            if unique_name: self.delete_cache[unique_name] = now
            self.delete_cache = {k: v for k, v in self.delete_cache.items() if now - v < 600}
            
            year_str = f" ({year})" if year else ""
            del_type = "媒体"
            
            if raw_type == "Movie": del_type = "电影"
            elif raw_type == "Series": del_type = "整剧"
            elif raw_type == "Season":
                del_type = "整季"
                s_num = ep_num if ep_num is not None else season_num
                title = f"{series_name or title} - 第 {s_num} 季" if s_num else f"{series_name or title}"
            elif raw_type == "Episode" or (series_name and ep_num is not None):
                del_type = "单集"
                s_str = str(season_num).zfill(2) if season_num is not None else "01"
                e_str = str(ep_num).zfill(2) if ep_num is not None else "XX"
                title = f"{series_name or '未知剧集'} S{s_str}E{e_str} {title}"
            
            msg = (f"🗑️ <b>系统告警：{del_type}被删除</b>\n\n"
                   f"🎬 <b>内容：</b>{title}{year_str}\n"
                   f"🕒 <b>时间：</b>{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n"
                   f"<i>* 该项目已从媒体库物理存储中被永久移除。</i>")
            
            with _use_which(_item_which(data)):
                primary_io = self._download_emby_image(item.get("Id"), 'Primary') if item.get("Id") else None
                backdrop_io = self._download_emby_image(item.get("Id"), 'Backdrop') if item.get("Id") else None
                if not primary_io and not backdrop_io and item.get("SeriesId"): primary_io = self._download_emby_image(item.get("SeriesId"), 'Primary')
            
            tmdb_img_url = None
            if not primary_io and not backdrop_io:
                tmdb_id = item.get("ProviderIds", {}).get("Tmdb")
                if not tmdb_id and item.get("SeriesProviderIds"): tmdb_id = item.get("SeriesProviderIds", {}).get("Tmdb")
                tmdb_key = cfg.get("tmdb_api_key")
                if tmdb_id and tmdb_key:
                    try:
                        m_type = "movie" if raw_type == "Movie" else "tv"
                        req_url = f"https://api.themoviedb.org/3/{m_type}/{tmdb_id}?api_key={tmdb_key}"
                        tmdb_res = requests.get(req_url, proxies=self._get_proxies(), timeout=5)
                        if tmdb_res.status_code == 200:
                            p_path = tmdb_res.json().get("poster_path")
                            if p_path: tmdb_img_url = f"https://image.tmdb.org/t/p/w500{p_path}"
                    except: pass
            
            tg_img = primary_io or backdrop_io or tmdb_img_url or REPORT_COVER_URL
            self.send_photo("sys_notify", tg_img, msg, platform="all", wecom_photo_io=tg_img)
        except Exception as e: logger.error(f"删除通知组装异常: {e}")

    def on_daily_report(self):
        chat_id = "sys_notify"
        # 🔥 时区修复：强制增加 'localtime'，与本地北京时间保持严格对齐
        where = "WHERE DateCreated >= date('now', 'localtime', '-1 day', 'start of day') AND DateCreated < date('now', 'localtime', 'start of day')"
        # 双服合并：两台昨天的播放次数相加，任一有播放就发日报
        count = playback_merge.sum_field(f"SELECT COUNT(*) as c FROM PlaybackActivity {where}", q=query_db)
        if count == 0:
            yesterday_str = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
            msg = (f"📅 <b>昨日日报 ({yesterday_str})</b>\n\n😴 昨天服务器静悄悄，大家都去现充了吗？\n\n📊 活跃用户：0 人\n⏳ 播放时长：0 小时")
            self.send_message(chat_id, msg, platform="all")
        else: self._cmd_stats(chat_id, 'yesterday', platform="all")

    def _get_proxies(self):
        proxy = cfg.get("proxy_url")
        return {"http": proxy, "https": proxy} if proxy else None

    def _download_user_image(self, user_id):
        host, key = _emby_conn(_src_which())
        if not key or not host or not user_id: return None
        try:
            url = f"{host}/emby/Users/{user_id}/Images/Primary?maxHeight=400&maxWidth=400&quality=90&api_key={key}"
            res = requests.get(url, timeout=5)
            if res.status_code == 200: return io.BytesIO(res.content)
        except: pass
        return None

    def _get_username(self, user_id):
        if not user_id: return "Unknown User"
        if user_id in self.user_cache: return self.user_cache[user_id]
        any_conn = False
        for w in _whichs():
            host, key = _emby_conn(w)
            if not key or not host: continue
            any_conn = True
            try:
                res = requests.get(f"{host}/emby/Users?api_key={key}", timeout=2)
                if res.status_code == 200:
                    for u in res.json(): self.user_cache[u['Id']] = u['Name']
            except: pass
            if user_id in self.user_cache:
                break
        if not any_conn: return user_id
        return self.user_cache.get(user_id, "Unknown User")

    def _get_subnet_key(self, ip):
        try:
            ip_obj = ipaddress.ip_address(ip)
            if ip_obj.version == 6:
                parts = ip_obj.exploded.split(':')
                return ':'.join(parts[:4]) + '::/64' 
            return ip
        except: return ip

    def _clean_location(self, loc):
        if not loc: return ""
        loc = re.sub(r'(中国|省|市|自治区|自治州|特别行政区|移动|联通|电信|铁通|教育网|广电|通信|数据中心|IDC)', ' ', loc)
        loc = re.sub(r'[^\u4e00-\u9fa5a-zA-Z0-9\s]', ' ', loc)
        loc = re.sub(r'\s+', ' ', loc).strip() 
        return loc

    def _get_location(self, ip):
        if not ip: return "未知"
        is_ipv6 = False
        try:
            ip_obj = ipaddress.ip_address(ip)
            if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local: return "局域网"
            is_ipv6 = (ip_obj.version == 6)
        except: pass
        
        cache_key = self._get_subnet_key(ip)
        if cache_key in self.ip_cache: return self.ip_cache[cache_key]

        loc = ""
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

        if not loc:
            try:
                res = requests.get(f"https://open.ipw.cn/api/ip/location?ip={ip}", headers=headers, timeout=3)
                if res.status_code == 200:
                    d = res.json().get('data', {})
                    if d.get('province') or d.get('city'):
                        loc = f"{d.get('province', '')} {d.get('city', '')}"
            except: pass

        if not loc:
            try:
                res = requests.get(f"https://ip.zxinc.org/api.php?type=json&ip={ip}", headers=headers, timeout=3)
                if res.status_code == 200:
                    d = res.json().get('data', {})
                    if d.get('location'):
                        loc = d.get('location') 
            except: pass

        if not loc:
            try:
                res = requests.get(f"https://whois.pconline.com.cn/ipJson.jsp?ip={ip}&json=true", headers=headers, timeout=3)
                if res.status_code == 200:
                    d = res.json()
                    if d.get('pro') or d.get('city'):
                        loc = f"{d.get('pro', '')} {d.get('city', '')}"
            except: pass

        loc = self._clean_location(loc)
        if not loc: loc = "IPv6 节点" if is_ipv6 else "未知地区"
            
        if loc != "未知地区":
            if len(self.ip_cache) > 1000: self.ip_cache.clear()
            self.ip_cache[cache_key] = loc 
            
        return loc

    def _download_emby_image(self, item_id, img_type='Primary', image_tag=None):
        """取 Emby 条目图片；上游 502/503 或网络抖动时短重试，避免通知集体掉通用封面。

        2026-12-20 15:58 库扫描一次补推 34 条，上游恰好 502，原来单次静默返回 None，
        整批入库通知都拿到同一张外站通用兜底图（看起来就是「海报不对」）。

        2026-12-22 修正两个坑：
        1. 原来传了 image_tag 就**不带 api_key**（三元表达式二选一），等于匿名请求，
           有 tag 时必然 401 → 通知直接没图。改成 tag 与 api_key 同时带上。
        2. 带上 UA：部分反代对空 UA 直接 403。
        """
        host, key = _emby_conn(_src_which())
        if not key or not host or not item_id: return None
        url = f"{host}/emby/Items/{item_id}/Images/{img_type}"
        params = {"maxHeight": 800, "maxWidth": 600, "quality": 90, "api_key": key}
        if image_tag:
            params["tag"] = image_tag
        last = ""
        for attempt in range(3):
            try:
                res = requests.get(url, params=params, timeout=12,
                                   headers={"User-Agent": "EmbyPulse/1.0"})
                if res.status_code == 200 and res.content:
                    return io.BytesIO(res.content)
                last = f"HTTP {res.status_code}"
                # 404/401 这类确定性失败重试无益，直接放弃
                if res.status_code not in (429, 500, 502, 503, 504):
                    break
            except Exception as e:
                last = type(e).__name__
            if attempt < 2:
                time.sleep(0.4 * (attempt + 1))
        logger.warning(f"[图片] 取图失败 {item_id}/{img_type}: {last or '空响应'}")
        return None

    def _lib_poster_pair(self, it):
        """入库通知的封面：竖版主图 + 横版背景，多级回退。

        2026-12-22 有一批（尤其新番单集）SeriesId 的 Primary 取不到，
        但图其实在库里，只是挂在 Thumb / ParentBackdrop 上，于是通知裸奔。
        这里按「剧集主图(带 tag) → 自身主图 → Thumb → 父级背景」依次试，
        两路各自独立回退，取到就停。
        """
        it = it or {}
        prev_w = _set_src_which(_item_which(it))
        try:
            # 扫描列表只取少量字段，图片 tag / 父级背景 id 要从详情里补
            if it.get("Id") and not (it.get("SeriesPrimaryImageTag") or it.get("ParentBackdropItemId")):
                det = self._lib_detail(it.get("Id")) or {}
                for k in ("SeriesPrimaryImageTag", "ParentBackdropItemId", "SeriesId", "ImageTags", "BackdropImageTags"):
                    if not it.get(k) and det.get(k):
                        it[k] = det.get(k)
            is_ep = (it.get("Type") or "") == "Episode"
            sid = it.get("SeriesId")
            iid = it.get("Id")
            poster_id = sid if is_ep else (sid or iid)
            stag = it.get("SeriesPrimaryImageTag")
            pbid = it.get("ParentBackdropItemId")

            prim = None
            for xid, typ, tag in ((poster_id, "Primary", stag), (iid, "Primary", None),
                                  (poster_id, "Thumb", None), (iid, "Thumb", None)):
                if not xid:
                    continue
                prim = self._download_emby_image(xid, typ, tag)
                if prim is not None:
                    break

            back = None
            for xid, typ in ((poster_id, "Backdrop"), (pbid, "Backdrop"), (iid, "Backdrop")):
                if not xid:
                    continue
                back = self._download_emby_image(xid, typ)
                if back is not None:
                    break
            if prim is None:
                # 刚入库时列表里的 tag 可能还没生效（Emby 在后台刷新元数据/抽帧），
                # 回读一次条目详情拿最新的 ImageTags 再试一轮，避免整条通知裸奔。
                det2 = self._lib_detail(poster_id) or {}
                tags2 = det2.get("ImageTags") or {}
                if tags2.get("Primary"):
                    prim = self._download_emby_image(poster_id, "Primary", tags2.get("Primary"))
                if prim is None:
                    time.sleep(0.5)
                    prim = self._download_emby_image(poster_id, "Primary", None)
                    if prim is None and iid != poster_id:
                        prim = self._download_emby_image(iid, "Primary", None)
            return prim, back
        finally:
            _set_src_which(prev_w)


    def _get_wecom_token(self):
        corpid = cfg.get("wecom_corpid"); corpsecret = cfg.get("wecom_corpsecret")
        proxy_url = cfg.get("wecom_proxy_url", "https://qyapi.weixin.qq.com").rstrip('/')
        if not corpid or not corpsecret: return None
        if self.wecom_token and time.time() < self.wecom_token_expires: return self.wecom_token
        try:
            res = requests.get(f"{proxy_url}/cgi-bin/gettoken?corpid={corpid}&corpsecret={corpsecret}", timeout=5).json()
            if res.get("errcode") == 0:
                self.wecom_token = res["access_token"]
                self.wecom_token_expires = time.time() + res["expires_in"] - 60
                return self.wecom_token
        except: pass
        return None

    def _html_to_wecom_text(self, html_text, inline_keyboard=None):
        text = html_text.replace("<b>", "【").replace("</b>", "】").replace("<i>", "").replace("</i>", "").replace("<code>", "").replace("</code>", "")
        text = re.sub(r"<a\s+href=['\"](.*?)['\"]>(.*?)</a>", r"\2: \1", text)
        if inline_keyboard and "inline_keyboard" in inline_keyboard:
            text += "\n\n"
            for row in inline_keyboard["inline_keyboard"]:
                for btn in row:
                    if "text" in btn and "url" in btn: text += f"🔗 {btn['text']}: {btn['url']}\n"
        return text.strip()

    def _set_wecom_menu(self):
        token = self._get_wecom_token(); agentid = cfg.get("wecom_agentid")
        proxy_url = cfg.get("wecom_proxy_url", "https://qyapi.weixin.qq.com").rstrip('/')
        if not token or not agentid: return
        
        menu_data = {
            "button": [
                {
                    "name": "数据大盘",
                    "sub_button": [
                        {"type": "click", "name": "📈 今日日报", "key": "/stats"},
                        {"type": "click", "name": "📅 本周周报", "key": "/weekly"},
                        {"type": "click", "name": "🗓️ 本月月报", "key": "/monthly"}
                    ]
                },
                {
                    "name": "媒体大厅",
                    "sub_button": [
                        {"type": "click", "name": "🟢 正在播放", "key": "/now"},
                        {"type": "click", "name": "🆕 最近入库", "key": "/latest"},
                        {"type": "click", "name": "📜 播放记录", "key": "/recent"}
                    ]
                },
                {
                    "name": "系统运维",
                    "sub_button": [
                        {"type": "click", "name": "🔍 资源搜索", "key": "/search"},
                        {"type": "click", "name": "📡 系统探针", "key": "/check"},
                        {"type": "click", "name": "🤖 帮助菜单", "key": "/help"}
                    ]
                }
            ]
        }
        
        try: 
            res = requests.post(f"{proxy_url}/cgi-bin/menu/create?access_token={token}&agentid={agentid}", json=menu_data, timeout=5)
            res_data = res.json()
            if res_data.get("errcode") == 0:
                logger.info("✅ [企微助手] 底部三栏菜单推送成功！")
            else:
                logger.error(f"❌ [企微助手] 菜单推送失败！错误码: {res_data.get('errcode')}, 详情: {res_data.get('errmsg')}")
        except Exception as e: 
            logger.error(f"❌ [企微助手] 菜单请求发生网络异常: {e}")

    def _send_wecom_message(self, text, inline_keyboard=None, touser="@all"):
        token = self._get_wecom_token(); agentid = cfg.get("wecom_agentid")
        proxy_url = cfg.get("wecom_proxy_url", "https://qyapi.weixin.qq.com").rstrip('/')
        if not token or not agentid: return
        try:
            content = self._html_to_wecom_text(text, inline_keyboard)
            if len(content.encode('utf-8')) > 2048:
                suffix = "\n\n[字数超限已被截断...]"
                max_bytes = 2048 - len(suffix.encode('utf-8')) - 5
                content = content.encode('utf-8')[:max_bytes].decode('utf-8', 'ignore') + suffix
                
            requests.post(f"{proxy_url}/cgi-bin/message/send?access_token={token}", json={"touser": touser, "msgtype": "text", "agentid": int(agentid), "text": {"content": content}}, timeout=10)
        except: pass

    def _send_wecom_photo(self, photo_bytes, html_text, inline_keyboard=None, touser="@all"):
        token = self._get_wecom_token(); agentid = cfg.get("wecom_agentid")
        proxy_url = cfg.get("wecom_proxy_url", "https://qyapi.weixin.qq.com").rstrip('/')
        if not token or not agentid: return
        
        pic_url = REPORT_COVER_URL
        try:
            if photo_bytes:
                upload_res = requests.post(f"{proxy_url}/cgi-bin/media/uploadimg?access_token={token}", files={"media": ("image.jpg", photo_bytes, "image/jpeg")}, timeout=15)
                if upload_res.status_code == 200 and upload_res.text.strip(): 
                    resp_json = upload_res.json()
                    if resp_json.get("errcode") == 0:
                        pic_url = resp_json.get("url", REPORT_COVER_URL)
        except: pass

        try:
            plain_text = re.sub(r'<[^>]+>', '', html_text).strip()
            lines = [line.strip() for line in plain_text.split('\n')]
            
            title = lines[0] if lines else "EmbyPulse 通知"
            if len(title.encode('utf-8')) > 128:
                title = title.encode('utf-8')[:120].decode('utf-8', 'ignore') + "..."

            desc = re.sub(r'\n{3,}', '\n\n', '\n'.join(lines[1:]).strip()) if len(lines) > 1 else ""
            if len(desc.encode('utf-8')) > 512:
                suffix = "...\n[字数超限，点击卡片阅读完整详情]"
                max_bytes = 512 - len(suffix.encode('utf-8')) - 5
                desc = desc.encode('utf-8')[:max_bytes].decode('utf-8', 'ignore') + suffix

            jump_url = cfg.get_main_public_url() or cfg.get("emby_host") or "https://emby.media"
            if inline_keyboard and "inline_keyboard" in inline_keyboard:
                try: jump_url = inline_keyboard["inline_keyboard"][0][0]["url"]
                except: pass
            else:
                links = re.findall(r"href=['\"](.*?)['\"]", html_text)
                if links: jump_url = links[0]

            item_id_match = re.search(r'id=([a-zA-Z0-9]+)', jump_url)
            if item_id_match and pic_url == REPORT_COVER_URL:
                item_id = item_id_match.group(1)
                base_emby = (cfg.get_main_public_url() or cfg.get("emby_host")).rstrip('/')
                local_emby = cfg.get("emby_host").rstrip('/')
                api_key = cfg.get('emby_api_key')
                
                img_type = "Primary"
                try:
                    if requests.head(f"{local_emby}/emby/Items/{item_id}/Images/Backdrop?api_key={api_key}", timeout=2).status_code == 200:
                        img_type = "Backdrop"
                except: pass
                pic_url = f"{base_emby}/emby/Items/{item_id}/Images/{img_type}?maxWidth=800&api_key={api_key}"

            pulse_url = cfg.get("pulse_url")
            if pulse_url and any(kw in title for kw in ["求片", "心愿", "报错", "工单", "风控", "系统告警", "安全告警"]):
                base_pulse = pulse_url.rstrip('/')
                if "求片" in title or "心愿" in title: jump_url = f"{base_pulse}/requests_admin"
                elif "报错" in title or "工单" in title: jump_url = f"{base_pulse}/requests_admin"
                elif "风控" in title: jump_url = f"{base_pulse}/risk"
                elif "用户" in title: jump_url = f"{base_pulse}/users"
                else: jump_url = base_pulse

            res = requests.post(f"{proxy_url}/cgi-bin/message/send?access_token={token}", json={"touser": touser, "msgtype": "news", "agentid": int(agentid), "news": {"articles": [{"title": title, "description": desc, "url": jump_url, "picurl": pic_url}]}}, timeout=10)
            if res.status_code != 200 or res.json().get("errcode", 0) != 0: self._send_wecom_message(html_text, inline_keyboard, touser)
        except: self._send_wecom_message(html_text, inline_keyboard, touser)

    def send_photo(self, chat_id, photo_io, caption, parse_mode="HTML", reply_markup=None, platform="all", wecom_photo_io=None):
        photo_bytes = None
        if isinstance(photo_io, (bytes, bytearray)):
            photo_bytes = bytes(photo_io)
        elif isinstance(photo_io, str):
            try:
                res = requests.get(photo_io, proxies=self._get_proxies() if "tmdb" in photo_io.lower() else None, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
                if res.status_code == 200: photo_bytes = res.content
            except Exception:
                pass
        else: photo_bytes = photo_io.read()

        wecom_photo_bytes = photo_bytes
        if wecom_photo_io is not None and wecom_photo_io != photo_io:
            if isinstance(wecom_photo_io, (bytes, bytearray)):
                wecom_photo_bytes = bytes(wecom_photo_io)
            elif isinstance(wecom_photo_io, str):
                try:
                    res = requests.get(wecom_photo_io, proxies=self._get_proxies() if "tmdb" in wecom_photo_io.lower() else None, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
                    if res.status_code == 200: wecom_photo_bytes = res.content
                except Exception:
                    pass
            else: wecom_photo_bytes = wecom_photo_io.read()

        if platform in ["all", "wecom"] and cfg.get("wecom_corpid"):
            threading.Thread(target=self._send_wecom_photo, args=(wecom_photo_bytes, caption, reply_markup, chat_id if platform == "wecom" else cfg.get("wecom_touser", "@all"))).start()

        if platform in ["all", "tg"] and cfg.get("tg_bot_token"):
            raw_cids = str(cfg.get("tg_chat_id", ""))
            tg_cids = [chat_id] if platform == "tg" else [c.strip() for c in raw_cids.replace('，', ',').split(',') if c.strip()]
            token = self._tg_token_for(chat_id, platform, reply_markup)

            for tg_cid in tg_cids:
                sent = False
                if photo_bytes:
                    data = {"chat_id": tg_cid, "caption": caption, "parse_mode": parse_mode}
                    if reply_markup: data["reply_markup"] = json.dumps(reply_markup)
                    # 图片发送走短超时 + 一次网络重试：原先 25s 超时无重试，
                    # 线路被重置时要干等很久才退回文本，表现为「发完指令半天没反应」。
                    for _att in range(2):
                        try:
                            r = requests.post(
                                f"https://api.telegram.org/bot{token}/sendPhoto", data=data,
                                files={"photo": ("image.jpg", io.BytesIO(photo_bytes), "image/jpeg")},
                                proxies=self._get_proxies(), timeout=(3, 8))
                            sent = (r.status_code == 200)
                            if not sent:
                                try:
                                    desc = (r.json() or {}).get("description") or ""
                                except Exception:
                                    desc = ""
                                logger.warning(f"[Bot发送] chat={tg_cid} 图片面板 HTTP {r.status_code} {desc or str(r.text)[:120]}，改发文本")
                            break
                        except Exception as e:
                            if _att == 0:
                                try: tgnet.rotate()
                                except Exception: pass
                                time.sleep(0.25)
                                continue
                            logger.warning(f"[Bot发送] chat={tg_cid} 图片面板异常 {_safe_err(e)}，改发文本")
                if not sent:
                    self.send_message(tg_cid, caption, parse_mode, reply_markup, platform="tg", token=token)

    def _ops_token(self) -> str:
        """运营 bot（channel_bot_token）。没配返回空串。"""
        return (cfg.get("channel_bot_token") or "").strip()

    def _tg_token_for(self, chat_id, platform, reply_markup=None) -> str:
        """普通管理员通知/工单推送/风控/登录提醒等一律用主 bot（@moli_pulse_bot）。

        只有「任务执行完成/失败」这类纯任务状态通知改走运营 bot（@mlhrkuBot），
        由调用方显式走 send_ops_message()，不经过这里，避免把工单等通知也搬走。
        """
        return (cfg.get("tg_bot_token") or "").strip()

    def send_ops_message(self, chat_id, text, parse_mode="HTML", reply_markup=None, platform="all"):
        """任务执行状态通知专用：只走运营 bot（channel_bot_token），不发到会员主 bot。

        未配置运营 bot，或管理员还没跟它 /start（chat not found）时只记日志，
        绝不回落到 @moli_pulse_bot（用户明确要求这类通知不要发给会员 bot）。
        """
        ops = self._ops_token()
        if not ops:
            logger.warning(f"[Bot发送] 未配置运营 bot（channel_bot_token），任务通知未发送：{str(text)[:40]}")
            return
        self.send_message(chat_id, text, parse_mode, reply_markup, platform=platform, token=ops)

    def send_message(self, chat_id, text, parse_mode="HTML", reply_markup=None, platform="all", token=None):
        if platform in ["all", "wecom"] and cfg.get("wecom_corpid"):
            threading.Thread(target=self._send_wecom_message, args=(text, reply_markup, chat_id if platform == "wecom" else cfg.get("wecom_touser", "@all"))).start()

        if platform in ["all", "tg"] and cfg.get("tg_bot_token"):
            raw_cids = str(cfg.get("tg_chat_id", ""))
            tg_cids = [chat_id] if platform == "tg" else [c.strip() for c in raw_cids.replace('，', ',').split(',') if c.strip()]
            token = token or self._tg_token_for(chat_id, platform, reply_markup)
            if not token:
                logger.warning(f"[Bot发送] 未配置可用 bot token，本条未发送：{str(text)[:40]}")
                return

            for tg_cid in tg_cids:
                if self._tg_send_text(tg_cid, text, parse_mode, reply_markup, token):
                    continue
                # 只有 HTML 被 Telegram 拒收（400 解析错）才退成纯文本重发；
                # 网络断开已经在上层重试过，这里再发一次只会更慢。
                _err_l = (self._last_send_err or "").lower()
                _parse_err = any(k in _err_l for k in (
                    "can't parse", "parse entities", "unsupported start tag",
                    "can't find end", "entity", "unclosed", "invalid", "bad request"))
                if parse_mode and _parse_err and self._tg_send_text(
                        tg_cid, _strip_tags(text), None, reply_markup, token):
                    logger.warning(f"[Bot发送] chat={tg_cid} HTML 解析失败，已按纯文本重发")
                    continue
                # 显式指定了别的 bot（如运营 bot 发任务通知）却没会话时，只记日志，
                # 绝不把这类通知回落到 @moli_pulse_bot（会员 bot）。
                main = (cfg.get("tg_bot_token") or "").strip()
                if token != main and self._ops_unreachable():
                    logger.warning(f"[Bot发送] 运营 bot 与 chat={tg_cid} 还没有会话，本条未发送；"
                                   "请管理员去 @mlhrkuBot 发一次 /start（不会回落用户 bot）")

    def _ops_unreachable(self) -> bool:
        """运营 bot 这次发不出去，是因为对方从没跟它说过话（不是网络/解析问题）。"""
        err = (getattr(self, "_last_send_err", "") or "").lower()
        return any(k in err for k in ("chat not found", "bot was blocked",
                                      "user is deactivated", "can't initiate"))

    def _tg_send_text(self, tg_cid, text, parse_mode=None, reply_markup=None, token=None):
        """发一条文本并如实回报成败，失败原因必须落日志。

        网络类错误（ConnectionReset/超时）快速重试 3 次，避免偶发断连把回复直接吞掉；
        只有 Telegram 明确报 HTML 解析失败时才返回 False 让上层退成纯文本重发。
        """
        token = token or (cfg.get("tg_bot_token") or "").strip()
        self._last_send_err = ""
        params = {"chat_id": tg_cid, "text": text}
        if parse_mode:
            params["parse_mode"] = parse_mode
        if reply_markup:
            params["reply_markup"] = json.dumps(reply_markup)
        for attempt in range(3):
            try:
                _t_send = time.time()
                # 全局限速：多用户同时回复时按 ~28 条/秒平滑放行，避免撞 Telegram 429 连坐所有人
                bot_user._tg_rate_acquire()
                r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=params,
                                  proxies=self._get_proxies(), timeout=(3, 6))
                _send_dt = time.time() - _t_send
                if _send_dt >= 1.5:
                    logger.info(f"[Bot发送] chat={tg_cid} 发送耗时 {_send_dt:.2f}s（第 {attempt + 1} 次）")
            except Exception as e:
                self._last_send_err = _safe_err(e)
                if attempt < 2:
                    try:
                        tgnet.rotate()
                    except Exception:
                        pass
                    time.sleep(0.25 * (attempt + 1))
                    continue
                logger.warning(f"[Bot发送] chat={tg_cid} 发送异常(已重试3次) {self._last_send_err}")
                return False
            if r.status_code == 200:
                return True
            if r.status_code == 429 and attempt < 2:
                # 按 Telegram 给的 retry_after 等（封顶 2s，避免单个回复长时间占住工作线程）
                _ra = 0
                try:
                    _ra = int((((r.json() or {}).get("parameters") or {}).get("retry_after") or 0))
                except Exception:
                    _ra = 0
                time.sleep(min(max(_ra, 1), 2.0) if _ra else 0.5 * (attempt + 1))
                continue
            if r.status_code in (500, 502, 503, 504) and attempt < 2:
                time.sleep(0.4 * (attempt + 1))
                continue
            try:
                desc = (r.json() or {}).get("description") or ""
            except Exception:
                desc = ""
            self._last_send_err = desc or str(r.text)[:120]
            logger.warning(f"[Bot发送] chat={tg_cid} HTTP {r.status_code} {self._last_send_err}")
            return False
        return False

    def send_private(self, chat_id, text, parse_mode="HTML", reply_markup=None) -> bool:
        """给单个用户私聊，返回 Telegram 是否真的收下了。

        send_message 是为群发设计的，内部把异常全吞了，判断不了成败；
        追剧提醒 / 退群宽限提醒要据此决定「记不记已通知」，所以单独走一个能回报结果的出口。
        reply_markup 可选（例如退群提醒里的「加入群组 / 我已加入，验证」按钮）。
        """
        token = cfg.get("tg_bot_token")
        cid = str(chat_id or "").strip()
        if not token or not cid:
            return False
        try:
            bot_user._tg_rate_acquire()
            payload = {"chat_id": cid, "text": text, "parse_mode": parse_mode,
                       "disable_web_page_preview": True}
            if reply_markup:
                payload["reply_markup"] = reply_markup
            r = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json=payload,
                proxies=self._get_proxies(), timeout=12)
            data = r.json() if r.content else {}
            if not data.get("ok"):
                logger.warning(f"[私聊] {cid} 发送失败: {data.get('description') or r.status_code}")
            return bool(data.get("ok"))
        except Exception as e:
            logger.warning(f"[私聊] {cid} 异常: {e}")
            return False

    def _polling_loop(self):
        token = cfg.get("tg_bot_token")
        # 预热一次出网线路：DoH 拿到可用 IPv4 之后，即使系统 DNS 抽风也能直连。
        try:
            tgnet.refresh(force=True)
        except Exception:
            pass
        logger.info(f"[Bot轮询] 出网线路={tgnet.current()}")
        backoff = 0
        while self.running:
            # 背压：队列积压到水位就先不拉新 update，让 Telegram 暂存；
            # 既不会丢指令，也避免把内存堆爆。
            try:
                self._wait_for_backlog()
            except Exception:
                pass
            raw_cids = str(cfg.get("tg_chat_id", ""))
            admin_ids = [c.strip() for c in raw_cids.replace('，', ',').split(',') if c.strip()]
            
            try:
                # allowed_updates 在 Telegram 侧是「粘性」的：只要历史上某次传过 ["message"]，
                # 之后不带该参数的 getUpdates 会沿用旧列表，callback_query 就永远不投递。
                # 症状非常有欺骗性——文字消息全正常，所有按钮点了毫无反应。所以每次都显式声明。
                res = requests.get(
                    f"https://api.telegram.org/bot{token}/getUpdates",
                    params={
                        "offset": self.offset,
                        "timeout": 20,
                        "allowed_updates": json.dumps([
                            "message", "edited_message", "callback_query",
                            "inline_query", "chosen_inline_result",
                            "my_chat_member", "chat_member", "chat_join_request",
                            "message_reaction", "pre_checkout_query",
                        ]),
                    },
                    proxies=self._get_proxies(), timeout=(2.5, 28),
                )
                if res.status_code == 200:
                    updates = res.json().get("result", [])
                    backoff = 0
                    if updates:
                        # 有流量就打一行：既证明链路通，也方便对账「用户说发了但 bot 说没收到」
                        logger.info(f"[Bot轮询] 本轮 {len(updates)} 条 update，最新 offset→{updates[-1].get('update_id')}")
                    for u in updates:
                        self.offset = u["update_id"] + 1
                        # 不要在这里按 tg_chat_id 过滤发送者。
                        # bot 现在同时服务管理员和普通会员，前置过滤会让
                        # 非管理员的消息根本进不到命令层（表现为「会员发命令毫无反应」）。
                        # 权限判断交给 bot_admin（白名单）与 bot_user（绑定校验）各自把关。
                        if "message" in u:
                            cid = str(u["message"]["chat"]["id"])
                            # 顺手把 TG 用户名/昵称落库：用户改 @username 后，下一条消息就同步过来
                            try:
                                _frm = u["message"].get("from") or {}
                            except Exception:
                                _frm = {}
                            _mt = u["message"].get("text", "")
                            # 群里开着隐私模式关闭时每条闲聊/表情都会推过来；纯文本既不是命令、
                            # 也没有待输入流程在等它，交给业务层也是无声结束。
                            # 这里直接跳过：不让闲聊占住该会话的串行队列，也避免后面误触发「正在输入」。
                            if not self._message_actionable(cid, _mt):
                                continue
                            # 入队给独立工作线程处理：即使查库/请求 Emby 偶发慢，
                            # 轮询线程也不会被卡住，后续消息与按钮还能继续收。
                            _frm_q = _frm if isinstance(_frm, dict) else {}
                            # 群聊类型 / 被回复者（reply_to_message）随消息一起入队，
                            # 供群聊定向赠予 /kk 使用
                            try:
                                _meta_q = bot_user.extract_msg_meta(u["message"])
                            except Exception:
                                _meta_q = {}
                            try:
                                self._submit_message(_mt, cid, "tg", _frm_q, _meta_q)
                            except Exception as _qe:
                                logger.warning(f"[Bot轮询] 投递消息失败，降级同步处理 cid={cid}: {_safe_err(_qe)}")
                                self._handle_message(_mt, cid, "tg")
                        elif "callback_query" in u:
                            cq = u["callback_query"]
                            try:
                                self._submit_callback(cq)
                            except Exception as _qe:
                                logger.warning(f"[Bot轮询] 投递回调失败: {_safe_err(_qe)}")
                        elif "chat_member" in u:
                            # 群成员变更（退群/被踢）：进入 3 天重新加入宽限期，逾期才封禁删除。
                            # 放到独立线程执行，避免 Emby 接口较慢时阻塞轮询影响其他消息。
                            _cm_upd = u.get("chat_member") or {}
                            try:
                                threading.Thread(
                                    target=self._handle_chat_member_update,
                                    args=(_cm_upd,), daemon=True, name="chat-member",
                                ).start()
                            except Exception as _ce:
                                logger.warning(f"[Bot轮询] 投递 chat_member 失败: {_safe_err(_ce)}")
                else:
                    logger.warning(f"[Bot轮询] HTTP {res.status_code} - {str(res.text)[:200]}")
                    time.sleep(5)
            # 异常必须落日志：原先的裸 except 会把「token 失效 / 网络不通 / 证书错误」
            # 全部静默吞掉，表现为「日志说已就绪、但 bot 完全不回话」，无法排查。
            except Exception as e:
                is_net = isinstance(e, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))
                if is_net:
                    # 长轮询连接被中间设备掐断/Connection reset 很常见：换线路后立刻重连，
                    # 不退避太久，否则用户消息会被白白拖慢几秒。
                    backoff = 0.6
                else:
                    backoff = min(backoff * 2, 30) if backoff >= 3 else (2 if backoff < 2 else 4)
                if is_net:
                    tgnet.rotate()
                logger.warning(f"[Bot轮询] 异常 {_safe_err(e)}；{backoff}s 后重试（线路 {tgnet.current()}）")
                time.sleep(backoff)

    def _handle_chat_member_update(self, upd, self_change=False):
        """处理 chat_member / my_chat_member 更新：用户在必须加入的群退群时联动处置。

        · 仅当旧状态是群成员、新状态为 left / kicked（或 restricted 且 is_member=假）时触发；
        · 群 chat_id 必须命中 force_join_chats 配置（兼容 -100 前缀）；
        · 具体的「未绑定仅记录、已绑定封禁删除」逻辑在 user_gate.on_member_left。
        """
        if not isinstance(upd, dict):
            return None
        if self_change:
            return None
        chat = upd.get("chat") or {}
        chat_id = str(chat.get("id") or "").strip()
        old = upd.get("old_chat_member") or {}
        new = upd.get("new_chat_member") or {}
        old_st = str(old.get("status") or "").lower()
        new_st = str(new.get("status") or "").lower()
        left = new_st in ("left", "kicked") or (
            new_st == "restricted" and new.get("is_member") is False)
        was_in = old_st in ("member", "administrator", "creator") or (
            old_st == "restricted" and bool(old.get("is_member")))
        joined = new_st in ("member", "administrator", "creator") or (
            new_st == "restricted" and bool(new.get("is_member")))
        was_out = old_st in ("left", "kicked") or (
            old_st == "restricted" and not old.get("is_member"))
        if not left and not (joined and was_out):
            return None
        user = new.get("user") or old.get("user") or upd.get("from") or {}
        if not isinstance(user, dict) or user.get("is_bot"):
            return None
        uid = user.get("id")
        if uid is None:
            return None
        if joined and was_out and not left:
            # 重新加入指定群组/频道：取消退群宽限期内的待删除状态（仅存在待处理记录时生效）
            try:
                from app.services import user_gate as _ug
                return _ug.on_member_joined(
                    self, str(uid), chat_id=chat_id,
                    chat_title=str(chat.get("title") or ""), source="chat_member")
            except Exception as e:
                logger.warning(
                    f"[强制加群] 处理重新入群事件失败 uid={uid} chat={chat_id}: {_safe_err(e)}")
                return None
        if not left or not was_in:
            return None
        try:
            from app.services import user_gate as _ug
            return _ug.on_member_left(
                self, str(uid), chat_id=chat_id,
                chat_title=str(chat.get("title") or ""), source="chat_member",
                tg_username=str(user.get("username") or ""),
                tg_name=str(user.get("first_name") or user.get("last_name") or "").strip())
        except Exception as e:
            logger.warning(
                f"[强制加群] 处理退群事件失败 uid={uid} chat={chat_id}: {_safe_err(e)}")
            return None

    def _handle_callback(self, cq):
        logger.info(f"[Bot按钮] cid={((cq.get('message') or {}).get('chat') or {}).get('id')} data={str(cq.get('data') or '')[:40]!r}")
        # 回调也要记 TG 身份：按钮里也能完成绑定，上下文必须在分发之前放好
        try:
            _frm = cq.get("from") or {}
            bot_user.set_tg_from(_frm)
            _cb_cid = str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
            if _cb_cid:
                bot_user.touch_tg_profile(_cb_cid, _frm)
        except Exception:
            pass
        # 会员菜单按钮（u_ 前缀）先交给用户命令层，避免落进管理端的回调分支
        if bot_user.handle_callback(cq, self):
            return

        data = cq.get("data", ""); cid = str(cq["message"]["chat"]["id"])
        mid = cq["message"]["message_id"]; cq_id = cq["id"]; token = cfg.get("tg_bot_token")
        proxies = self._get_proxies() 
        
        if not cq.get("_pre_acked"):
            try:
                bot_user._answer_cb_query_async(cq_id, "", token)
            except Exception:
                pass

        if data.startswith("risk_ban_"):
            uid = data.replace("risk_ban_", "")
            from app.services.risk_service import ban_user, log_risk_action
            
            operator = cq.get('from', {}).get('first_name', 'Admin')
            target_username = self._get_username(uid) 
            
            if ban_user(uid):
                log_risk_action(uid, target_username, "ban", f"机器快捷执法 (操作人: {operator})")
                action_text = f"✅ 已成功封禁该违规账号！\n(执行人: {operator})"
            else:
                action_text = "❌ 封禁失败，可能 API 权限不足。"
                
            msg_obj = cq["message"]
            orig_text = msg_obj.get("text", "风控警报")
            new_text = f"{orig_text}\n\n━━━━━━━━━━━━━━\n{action_text}"
            try: requests.post(f"https://api.telegram.org/bot{token}/editMessageText", json={"chat_id": cid, "message_id": mid, "text": new_text, "reply_markup": {"inline_keyboard": []}}, proxies=proxies, timeout=5)
            except: pass
            return

        if data.startswith("feed_"):
            parts = data.split("_")
            action = parts[1]; feed_id = int(parts[2])
            status_map = {"fix": 1, "done": 2, "reject": 3}
            status_text = {"fix": "🛠️ 已标记：修复中", "done": "✅ 已标记：修复完成", "reject": "❌ 已标记：暂不处理(忽略)"}
            
            if action in status_map:
                query_db("UPDATE media_feedback SET status = ? WHERE id = ?", (status_map[action], feed_id))
                msg_obj = cq["message"]
                operator = cq.get('from', {}).get('first_name', 'Admin')
                if "caption" in msg_obj:
                    orig_text = msg_obj.get("caption", "资源报错工单")
                    new_text = f"{orig_text}\n\n━━━━━━━━━━━━━━\n{status_text[action]}\n(操作人: {operator})"
                    try: requests.post(f"https://api.telegram.org/bot{token}/editMessageCaption", json={"chat_id": cid, "message_id": mid, "caption": new_text, "reply_markup": {"inline_keyboard": []}}, proxies=proxies, timeout=5)
                    except: pass
                else:
                    orig_text = msg_obj.get("text", "资源报错工单")
                    new_text = f"{orig_text}\n\n━━━━━━━━━━━━━━\n{status_text[action]}\n(操作人: {operator})"
                    try: requests.post(f"https://api.telegram.org/bot{token}/editMessageText", json={"chat_id": cid, "message_id": mid, "text": new_text, "reply_markup": {"inline_keyboard": []}}, proxies=proxies, timeout=5)
                    except: pass
            return

        if data.startswith("req_"):
            parts = data.split("_")
            action = parts[1] 
            
            if action == "reject" and len(parts) > 2 and parts[2] == "menu":
                tid = parts[3]
                reasons = ["影片未上映", "剧集未开播", "未找到可用资源", "质量太差等待洗版"]
                keyboard = {"inline_keyboard": [
                    [{"text": reasons[0], "callback_data": f"req_reject_do_{tid}_0"}, {"text": reasons[1], "callback_data": f"req_reject_do_{tid}_1"}],
                    [{"text": reasons[2], "callback_data": f"req_reject_do_{tid}_2"}, {"text": reasons[3], "callback_data": f"req_reject_do_{tid}_3"}],
                    [{"text": "🔙 取消返回", "callback_data": f"req_back_{tid}"}]
                ]}
                try: requests.post(f"https://api.telegram.org/bot{token}/editMessageReplyMarkup", json={"chat_id": cid, "message_id": mid, "reply_markup": keyboard}, proxies=proxies, timeout=5)
                except: pass
                return
            
            elif action == "back":
                # 旧卡片返回键统一重建为带 season 的新版回调，避免同一 TMDB 多季串单。
                tid = parts[2]
                row = query_db("SELECT season, status, title FROM media_requests WHERE tmdb_id = ? ORDER BY season LIMIT 1", (tid,), one=True)
                if not row:
                    return
                season = int(row["season"] or 0)
                keyboard = bot_user._request_admin_keyboard(int(row["status"] or 0), int(tid), season)
                try:
                    requests.post(f"https://api.telegram.org/bot{token}/editMessageReplyMarkup", json={"chat_id": cid, "message_id": mid, "reply_markup": keyboard}, proxies=proxies, timeout=5)
                except Exception as e:
                    logger.warning(f"[求片] 重建旧卡片失败: {e}")
                return

            tid = parts[2]; reject_reason = None
            if action == "reject" and len(parts) > 2 and parts[2] == "do":
                tid = parts[3]; r_idx = int(parts[4])
                reasons = ["影片未上映", "剧集未开播", "未找到可用资源", "质量太差等待洗版"]
                reject_reason = reasons[r_idx]; action_db = "reject"
            else:
                action_db = action

            rows = query_db("SELECT tmdb_id, season, title, media_type, year FROM media_requests WHERE tmdb_id = ? AND status IN (0, 1, 4)", (tid,))
            if not rows:
                try: requests.post(f"https://api.telegram.org/bot{token}/editMessageReplyMarkup", json={"chat_id": cid, "message_id": mid, "reply_markup": {"inline_keyboard": []}}, proxies=proxies, timeout=5)
                except: pass
                return
                
            if action_db == "approve":
                if not _mp_on():
                    action_text = "🖐 已接单：请手动上片，完成后点「已上片」"
                else:
                    action_text = "✅ 已审批：推送 MP 自动下载"
            elif action_db == "manual":
                action_text = "✅ 已接单：手动上片，好了点「已上片完成」"
            elif action_db == "finish":
                action_text = "✅ 已标记入库"
            elif action_db == "reject":
                action_text = f"❌ 已拒绝 ({reject_reason})"

            for r in rows:
                if action_db == "approve" and _mp_on():
                    change = bot_user._mp_subscribe(r)
                    target_status = 1 if change[0] else 4
                elif action_db == "approve":
                    target_status = 4
                elif action_db == "manual":
                    target_status = 4
                elif action_db == "finish":
                    target_status = 2
                else:
                    target_status = 3
                bot_user.change_request_status(
                    r["tmdb_id"], r["season"], target_status,
                    reason=reject_reason if action_db == "reject" else None,
                    source="legacy_bot", bot=self,
                )
                
            msg_obj = cq["message"]
            operator = cq.get('from', {}).get('first_name', 'Admin')
            if "caption" in msg_obj:
                orig_caption = msg_obj.get("caption", "求片请求")
                new_caption = f"{orig_caption}\n\n━━━━━━━━━━━━━━\n{action_text}\n(操作人: {operator})"
                try: requests.post(f"https://api.telegram.org/bot{token}/editMessageCaption", json={"chat_id": cid, "message_id": mid, "caption": new_caption, "reply_markup": {"inline_keyboard": []}}, proxies=proxies, timeout=5)
                except: pass
            else:
                orig_text = msg_obj.get("text", "求片请求")
                new_text = f"{orig_text}\n\n━━━━━━━━━━━━━━\n{action_text}\n(操作人: {operator})"
                try: requests.post(f"https://api.telegram.org/bot{token}/editMessageText", json={"chat_id": cid, "message_id": mid, "text": new_text, "reply_markup": {"inline_keyboard": []}}, proxies=proxies, timeout=5)
                except: pass

    def _set_commands(self):
        token = cfg.get("tg_bot_token")
        if not token: return
        # 会员命令：所有人输入 / 都能看到，里面不含任何管理命令
        base = list(bot_user.USER_COMMANDS_META)
        # /search 已并入 USER_COMMANDS_META，这里不再单独追加
        url = f"https://api.telegram.org/bot{token}/setMyCommands"
        proxies = self._get_proxies()

        def push(payload, tag):
            """TG 偶尔 connection reset，重试三次再放弃。"""
            for attempt in range(3):
                try:
                    r = requests.post(url, json=payload, proxies=proxies, timeout=15)
                    if r.status_code == 200:
                        return True
                except Exception:
                    pass
                time.sleep(0.6 * (attempt + 1))
            logger.warning(f"[命令表] {tag} 下发失败（已重试 3 次）")
            return False

        ok_user = push({"commands": base}, "会员菜单")

        # 管理员：按私聊 scope 单独再下发一套（会员 + 管理），同名命令以管理口径为准
        overlay = {c["command"]: c for c in bot_admin.ADMIN_COMMANDS_META}
        cmds = [overlay.get(c["command"], c) for c in base]
        seen = {c["command"] for c in cmds}
        cmds += [c for c in bot_admin.ADMIN_COMMANDS_META if c["command"] not in seen]
        ids = bot_admin.admin_ids()
        ok_n = 0
        for aid in ids:
            try:
                cid_int = int(str(aid).strip())
            except (TypeError, ValueError):
                logger.warning(f"[命令表] 白名单里的 {aid} 不是数字 ID，跳过专属菜单")
                continue
            if push({"commands": cmds, "scope": {"type": "chat", "chat_id": cid_int}}, f"管理员 {aid} 专属菜单"):
                ok_n += 1
        logger.info(
            f"📋 [命令表] 会员 {len(base)} 条（{'已下发' if ok_user else '下发失败'}）；"
            f"管理员 {len(cmds)} 条，成功 {ok_n}/{len(ids)} 人"
        )

    def _message_actionable(self, cid, text) -> bool:
        """这条消息是否可能触发处理：只有 / 命令，或当前会话正在等用户输入。"""
        raw = str(text or "").strip()
        if not raw:
            return False
        if raw.startswith("/"):
            return True
        try:
            return bool(bot_user._pending_get(cid))
        except Exception:
            return False

    def _needs_typing(self, cid, text) -> bool:
        """只有真正会被处理的消息才发 sendChatAction。

        群聊每条闲聊都发一次 typing，群头就会一直挂着「正在输入…」；
        而且 sendChatAction 和按钮回执共用辅助线程池，刷屏会把回执也拖慢。
        """
        raw = str(text or "").strip()
        if not raw:
            return False
        try:
            if bot_user._pending_get(cid):
                return True
        except Exception:
            pass
        if not raw.startswith("/"):
            return False
        try:
            cmd = raw.split()[0][1:].split("@")[0].lower()
        except Exception:
            return False
        if not cmd:
            return False
        if cmd in getattr(bot_user, "_GONE_CMDS", ()):
            return False
        if cmd in getattr(bot_user, "_HANDLERS", {}):
            return True
        try:
            if cmd in getattr(bot_admin, "_HANDLERS", {}):
                return True
        except Exception:
            pass
        return cmd in ("stats", "weekly", "monthly", "yearly", "now", "recent", "check")

    def _handle_message(self, text, cid, platform="tg"):
        text = (text or "").strip()
        logger.info(f"[Bot收信] cid={cid} text={text[:60]!r}")

        # 先归一化 /stats@MyBot 这类带机器人名的下发形式。
        # 原实现把这一步放在管理命令之后，导致 /new@MyBot 之类根本匹配不到。
        if text.startswith("/") and "@" in text.split()[0]:
            head, _, rest = text.partition(" ")
            text = (head.split("@")[0] + (" " + rest if rest else "")).strip()

        # 群聊定向赠予 /kk：群 chat_id 不是用户 chat_id，必须在用户门禁 / 绑定校验之前处理
        if platform == "tg" and text.startswith("/"):
            try:
                if bot_user.handle_gift_command(self, text, cid, platform):
                    return
            except Exception as _ge:
                logger.warning(f"[定向赠予] 处理异常 cid={cid}: {_safe_err(_ge)}")
                return

        # 收到会处理的消息才提示「正在输入」；括号里刚才的闲聊不会再触发。
        if platform == "tg" and self._needs_typing(cid, text):
            try:
                bot_user._tg_chat_action(cid, "typing")
            except Exception:
                pass

        # 0) 双门禁（成员资格 + 安全码）：受限的 TG 用户命令一律拦下并回对应引导卡片；
        #    把命令名传进去，/bind /safecode /resetpw 等「满足门禁所需」的指令仍然放行
        if platform == "tg" and text.startswith("/"):
            _ok_gate = False
            try:
                _cmd_head = text[1:].split()[0].split("@")[0].lower() if len(text) > 1 else ""
                _ok_gate = bool(bot_user._require_join(self, cid, platform, cmd=_cmd_head))
            except Exception as _e:
                logger.warning(f"[强制加群] 命令入口校验异常，按受限处理 cid={cid}: {_e}")
                _ok_gate = False
            if not _ok_gate:
                return

        # 0) 面板「待输入」：用户点了按钮，正等着他回一句话。
        #    必须排在命令分发之前——他回的是纯文本，命令层不认，
        #    漏了这步会出现「点了兑换、回了时长、bot 毫无反应」。
        if bot_user.handle_pending(text, cid, platform, self):
            return

        # 1) 管理员命令优先：命中即消费，未命中落回后续分发链
        if bot_admin.handle_command(text, cid, platform, self):
            return

        # 2) 会员命令：自助查询 / 绑定 / 签到 / 注册
        if bot_user.handle_command(text, cid, platform, self):
            return

        # 3) 全站统计类命令仅管理员可用。
        # 这些命令汇总的是所有人的播放数据，早期实现对所有 chat_id 开放，
        # 等于把服务器运营数据直接暴露给任意用户。
        admin_only = ("/stats", "/weekly", "/monthly", "/yearly", "/now", "/recent", "/check")
        if text.startswith(admin_only) and not bot_admin._can_manage_cmd(cid):
            return self.send_message(
                cid, "⛔ 该命令仅管理员可用。\n发 /help 查看会员命令。", platform=platform
            )

        if text.startswith("/search"): self._cmd_search(cid, text, platform)
        elif text.startswith("/stats"): self._cmd_stats(cid, 'day', platform)
        elif text.startswith("/weekly"): self._cmd_stats(cid, 'week', platform)
        elif text.startswith("/monthly"): self._cmd_stats(cid, 'month', platform)
        elif text.startswith("/yearly"): self._cmd_stats(cid, 'year', platform)
        elif text.startswith("/now"): self._cmd_now(cid, platform)
        elif text.startswith("/latest"): self._cmd_latest(cid, platform)
        elif text.startswith("/recent"): self._cmd_recent(cid, platform)
        elif text.startswith("/check"): self._cmd_check(cid, platform)
        elif text.startswith("/help"): self._cmd_help(cid, platform)

    def _cmd_latest(self, cid, platform):
        try:
            ws = _allowed_whichs(cid)
            blocks, errs = [], []
            for w in ws:
                host, key = _emby_conn(w)
                user_id = get_admin_id(w) if (host and key) else None
                if not user_id:
                    errs.append("identity"); continue
                fields = "DateCreated,Name,SeriesName,Type,ParentIndexNumber,IndexNumber"
                url = f"{host}/emby/Users/{user_id}/Items/Latest"
                params = {"IncludeItemTypes": "Movie,Episode", "Limit": 8, "Fields": fields, "api_key": key}

                res = requests.get(url, params=params, timeout=10)
                if res.status_code != 200:
                    errs.append("query"); continue

                items = res.json()
                if not items:
                    continue

                title = "🆕 <b>最近入库 (Top 8)</b>"
                if len(ws) > 1:
                    title += f" · {_which_cn(w)}"
                msg = title + "\n\n"
                for i in items:
                    name = i.get("Name", "未知")
                    item_type = i.get("Type")

                    if item_type == "Episode" and i.get("SeriesName"):
                        s_idx = str(i.get("ParentIndexNumber", 0)).zfill(2) if i.get("ParentIndexNumber") is not None else "01"
                        e_idx = str(i.get("IndexNumber", 0)).zfill(2) if i.get("IndexNumber") is not None else "XX"
                        name = f"《{i.get('SeriesName')}》 S{s_idx}E{e_idx} {name}"
                    elif item_type == "Movie":
                        name = f"《{name}》"

                    date_raw = i.get("DateCreated")
                    date_str = date_raw[:10] if date_raw else "未知时间"
                    type_icon = "🎬" if item_type == "Movie" else "📺"

                    msg += f"{type_icon} <code>{date_str}</code> | <b>{name}</b>\n"

                blocks.append(msg.strip())
            if blocks:
                return self.send_message(cid, "\n\n".join(blocks), platform=platform)
            if len(errs) == len(ws):
                if all(e == "identity" for e in errs):
                    return self.send_message(cid, "❌ 错误: 无法获取 Emby 用户身份", platform=platform)
                return self.send_message(cid, "❌ 查询失败", platform=platform)
            return self.send_message(cid, "📭 最近没有新入库的资源", platform=platform)
        except Exception as e:
            logger.error(f"[Bot] latest query error: {e}")
            self.send_message(cid, "❌ 查询异常", platform=platform)

    def _extract_tech_info(self, item):
        sources = item.get("MediaSources", [])
        if not sources: return "📼 未知"
        info_parts = []
        video = next((s for s in sources[0].get("MediaStreams", []) if s.get("Type") == "Video"), None)
        if video:
            w = video.get("Width", 0)
            if w >= 3800: res = "4K"
            elif w >= 1900: res = "1080P"
            elif w >= 1200: res = "720P"
            else: res = "SD"
            extra = []
            v_range = video.get("VideoRange", "")
            title = video.get("DisplayTitle", "").upper()
            if "HDR" in v_range or "HDR" in title: extra.append("HDR")
            if "DOVI" in title or "DOLBY VISION" in title: extra.append("DoVi")
            res_str = f"{res} {' '.join(extra)}"
            info_parts.append(res_str.strip())
            bitrate = sources[0].get("Bitrate", 0)
            if bitrate > 0: info_parts.append(f"{round(bitrate / 1000000, 1)}Mbps")
        return " | ".join(info_parts) if info_parts else "📼 未知"

    def _cmd_search(self, chat_id, text, platform):
        if not bot_user.get_binding(chat_id):
            bot_user._require_bind(self, chat_id, platform)
            return
        parts = text.split(' ', 1)
        if len(parts) < 2: return self.send_message(chat_id, "🔍 请使用: /search 关键词", platform=platform)
        keyword = parts[1].strip()
        ws = _allowed_whichs(chat_id)
        blocks, errs = [], []
        try:
            for w in ws:
                host, key = _emby_conn(w)
                user_id = get_admin_id(w) if (host and key) else None
                if not user_id:
                    errs.append("identity"); continue
                try:
                    fields = "ProductionYear,Type,Id" 
                    url = f"{host}/emby/Users/{user_id}/Items"
                    params = {"SearchTerm": keyword, "IncludeItemTypes": "Movie,Series", "Recursive": "true", "Fields": fields, "Limit": 5, "api_key": key}
                    res = requests.get(url, params=params, timeout=10)
                    if res.status_code != 200:
                        errs.append("query"); continue
                    items = res.json().get("Items", [])
                    if not items:
                        continue
                    
                    top = items[0]
                    type_raw = top.get("Type")
                    tech_info_str = "查询中..."; ep_count_str = ""; details = {}

                    try:
                        if type_raw == "Series":
                            meta_url = f"{host}/emby/Users/{user_id}/Items/{top['Id']}?Fields=Overview,CommunityRating,Genres,RecursiveItemCount&api_key={key}"
                            details = requests.get(meta_url, timeout=5).json()
                            ep_count = details.get("RecursiveItemCount", 0)
                            ep_count_str = f"📊 共 {ep_count} 集"
                            sample_url = f"{host}/emby/Users/{user_id}/Items?ParentId={top['Id']}&Recursive=true&IncludeItemTypes=Episode&Limit=1&Fields=MediaSources&api_key={key}"
                            sample_res = requests.get(sample_url, timeout=5)
                            if sample_res.status_code == 200 and sample_res.json().get("Items"):
                                tech_info_str = self._extract_tech_info(sample_res.json().get("Items")[0])
                        else:
                            detail_url = f"{host}/emby/Users/{user_id}/Items/{top['Id']}?Fields=Overview,CommunityRating,Genres,MediaSources&api_key={key}"
                            details = requests.get(detail_url, timeout=8).json()
                            tech_info_str = self._extract_tech_info(details)
                    except Exception: tech_info_str = "暂无技术信息"

                    name = details.get("Name", top.get("Name"))
                    year = details.get("ProductionYear", top.get("ProductionYear"))
                    year_str = f"({year})" if year else ""
                    rating = details.get("CommunityRating", "N/A")
                    genres = " / ".join(details.get("Genres", [])[:3]) or "未分类"
                    
                    overview = str(details.get("Overview") or "")
                    overview = re.sub(r'<[^>]+>', '', overview).strip()
                    if not overview: overview = "暂无简介"
                    if len(overview) > 120: overview = overview[:120] + "..."
                    
                    type_icon = "🎬" if type_raw == "Movie" else "📺"
                    info_line = f"{ep_count_str} | {tech_info_str}" if type_raw == "Series" else tech_info_str
                    
                    base_url = _public_base(w)
                    play_url = f"{base_url}/web/index.html#!/item?id={top.get('Id')}&serverId={top.get('ServerId')}"

                    caption = (f"{type_icon} <b>{name}</b> {year_str}\n"
                               f"⭐️ {rating}  |  🎭 {genres}\n"
                               f"💿 {info_line}\n\n"
                               f"📝 <b>剧情简介：</b>\n{overview}\n")
                    if len(ws) > 1:
                        caption = f"🌐 <b>{_which_cn(w)}</b>\n" + caption
                    
                    if len(items) > 1:
                        caption += "\n🔎 <b>其他结果：</b>\n"
                        for i, sub in enumerate(items[1:]):
                            sub_year = f"({sub.get('ProductionYear')})" if sub.get('ProductionYear') else ""
                            sub_type = "📺" if sub.get("Type") == "Series" else "🎬"
                            caption += f"{sub_type} {sub.get('Name')} {sub_year}\n"
                    
                    keyboard = {"inline_keyboard": [[{"text": "▶️ 立即播放", "url": play_url}]]}
                    with _use_which(w):
                        primary_io = self._download_emby_image(top.get("Id"), 'Primary')
                        backdrop_io = self._download_emby_image(top.get("Id"), 'Backdrop')

                    tg_img = primary_io or backdrop_io or REPORT_COVER_URL
                    wecom_img = backdrop_io or primary_io or REPORT_COVER_URL
                    blocks.append((caption.strip(), tg_img, wecom_img, keyboard))
                except Exception:
                    errs.append("query"); continue
            if not blocks:
                if errs and len(errs) == len(ws):
                    if all(e == "identity" for e in errs):
                        return self.send_message(chat_id, "❌ 错误: 无法获取 Emby 用户身份", platform=platform)
                    return self.send_message(chat_id, "❌ 搜索失败", platform=platform)
                return self.send_message(chat_id, f"📭 未找到与 <b>{keyword}</b> 相关的资源", platform=platform)
            for caption, tg_img, wecom_img, keyboard in blocks:
                self.send_photo(chat_id, tg_img, caption, reply_markup=keyboard, platform=platform, wecom_photo_io=wecom_img)
        except Exception as e:
            self.send_message(chat_id, "❌ 搜索时发生错误", platform=platform)

    def _cmd_stats(self, chat_id, period='day', platform="tg"):
        where, params = get_base_filter('all') 
        titles = {'day': '今日日报', 'yesterday': '昨日日报', 'week': '本周周报', 'month': '本月月报', 'year': '年度报告'}
        title_cn = titles.get(period, '数据报表')
        
        # 🔥 时区修复：强制增加 'localtime' 统一划界
        if period == 'week': where += " AND DateCreated > date('now', 'localtime', '-7 days')"
        elif period == 'month': where += " AND DateCreated > date('now', 'localtime', 'start of month')"
        elif period == 'year': where += " AND DateCreated > date('now', 'localtime', 'start of year')"
        elif period == 'yesterday': where += " AND DateCreated >= date('now', 'localtime', '-1 day', 'start of day') AND DateCreated < date('now', 'localtime', 'start of day')"
        else: where += " AND DateCreated > date('now', 'localtime', 'start of day')"
        
        dual = playback_merge.dual_enabled()
        try:
            if dual:
                # 双服合并：次数/时长直接相加，人数与榜单按「同名同人 / 同名同片」合并
                plays = playback_merge.sum_field(
                    f"SELECT COUNT(*) as c FROM PlaybackActivity {where}", params, "c", q=query_db)
            else:
                plays_res = query_db(f"SELECT COUNT(*) as c FROM PlaybackActivity {where}", params)
                if not plays_res: raise Exception("DB Error")
                plays = plays_res[0]['c']
            if period in ("day", "yesterday"):
                # 日/昨日都按实际重叠秒数裁剪，跨零点的会话不再整条算给开始那天
                _nd = datetime.datetime.now()
                _sd = _nd.replace(hour=0, minute=0, second=0, microsecond=0)
                if period == "yesterday":
                    _ed = _sd
                    _sd = datetime.datetime.fromtimestamp(_sd.timestamp() - 24 * 3600)
                else:
                    _ed = _nd
                dur = self._window_duration_seconds(_sd, _ed)
            elif dual:
                dur = playback_merge.sum_field(
                    f"SELECT SUM(PlayDuration) as c FROM PlaybackActivity {where}", params, "c", q=query_db)
            else:
                dur_res = query_db(f"SELECT SUM(PlayDuration) as c FROM PlaybackActivity {where}", params)
                dur = dur_res[0]['c'] if dur_res and dur_res[0]['c'] else 0
            hours = round(dur / 3600, 1)
            if dual:
                users = playback_merge.active_users(where, params, q=query_db)
            else:
                users_res = query_db(f"SELECT COUNT(DISTINCT UserId) as c FROM PlaybackActivity {where}", params)
                users = users_res[0]['c'] if users_res else 0

            user_str = ""
            if dual:
                top_merged = playback_merge.top_users(where, params, limit=5, q=query_db)
                for i, u in enumerate(top_merged):
                    h = round(u['secs'] / 3600, 1)
                    prefix = ['🥇','🥈','🥉'][i] if i < 3 else f"{i+1}."
                    user_str += f"{prefix} {u['name']} ({h}h)\n"
                if not top_merged: user_str = "暂无数据\n"
            else:
                top_users = query_db(f"SELECT UserId, SUM(PlayDuration) as t FROM PlaybackActivity {where} GROUP BY UserId ORDER BY t DESC LIMIT 5", params)
                if top_users:
                    for i, u in enumerate(top_users):
                        name = self._get_username(u['UserId'])
                        h = round(u['t'] / 3600, 1)
                        prefix = ['🥇','🥈','🥉'][i] if i < 3 else f"{i+1}."
                        user_str += f"{prefix} {name} ({h}h)\n"
                else: user_str = "暂无数据\n"

            if dual:
                tops_merged = playback_merge.top_items(where, params, limit=10, q=query_db)
                top_content = ""
                for i, (nm, c) in enumerate(tops_merged):
                    prefix = ['🥇','🥈','🥉'][i] if i < 3 else f"{i+1}."
                    top_content += f"{prefix} {nm} ({c}次)\n"
                if not tops_merged: top_content = "暂无数据\n"
            else:
                tops = query_db(f"SELECT ItemName, COUNT(*) as c FROM PlaybackActivity {where} GROUP BY ItemName ORDER BY c DESC LIMIT 10", params)
                top_content = ""
                if tops:
                    for i, item in enumerate(tops):
                        prefix = ['🥇','🥈','🥉'][i] if i < 3 else f"{i+1}."
                        top_content += f"{prefix} {item['ItemName']} ({item['c']}次)\n"
                else: top_content = "暂无数据\n"
            
            yesterday_date = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%m-%d")
            title_display = f"{title_cn} ({yesterday_date})" if period == 'yesterday' else title_cn
            
            caption = (f"📊 <b>EmbyPulse {title_display}</b>\n\n"
                       f"📈 <b>数据大盘</b>\n"
                       f"▶️ 总播放量：{plays} 次\n"
                       f"⏱️ 总播放时长：{hours} 小时\n"
                       f"👥 活跃人数：{users} 人\n\n"
                       f"🏆 <b>活跃用户 Top 5</b>\n"
                       f"{user_str}\n"
                       f"🔥 <b>热门内容 Top 10</b>\n"
                       f"{top_content}")
            
            if HAS_PIL:
                img = report_gen.generate_report('all', period)
                if img: self.send_photo(chat_id, img, caption.strip(), platform=platform)
                else: self.send_message(chat_id, caption.strip(), platform=platform)
            else: self.send_photo(chat_id, REPORT_COVER_URL, caption.strip(), platform=platform)
        except Exception as e:
            self.send_message(chat_id, f"❌ 统计失败", platform=platform)

    # ==========================================================
    # 播放榜单（日榜 / 周榜）：统计 + 推送 + 定时
    # ==========================================================

    _STATS_TITLES = {"day": "播放日榜", "today": "播放日榜",
                     "week": "播放周榜", "month": "播放月榜"}
    _STATS_BRAND = "茉莉Emby"
    _STATS_TAG = {"day": "DayRanks", "today": "DayRanks",
                  "week": "WeekRanks", "month": "MonthRanks"}
    _VARIETY_GENRES = ("综艺", "真人秀", "脱口秀", "访谈", "选秀", "晚会", "talk show")

    def _stats_range(self, period="day"):
        """返回 (where, params, 统计区间说明)。

        日榜算「当天 0 点到现在」（用户要求 18:30 推当天榜）；
        周榜算「本周一到现在」，周日晚上推刚好覆盖周一到周日。
        """
        where, params = get_base_filter('all')
        today = datetime.date.today()
        if period == "week":
            start = today - datetime.timedelta(days=today.weekday())
            span = "%s ~ %s（本周）" % (start.strftime("%m-%d"), today.strftime("%m-%d"))
        elif period == "month":
            start = today.replace(day=1)
            span = "%s 至今" % today.strftime("%Y-%m")
        else:
            start = today
            span = str(today)
        where += " AND DateCreated >= '%s 00:00:00'" % start.strftime("%Y-%m-%d")
        return where, params, span

    @staticmethod
    def _fmt_dur(secs):
        """秒数 → 「1 小时 59 分钟」/「58 分钟」。"""
        try:
            m = int(round(float(secs or 0) / 60.0))
        except Exception:
            m = 0
        if m <= 0:
            return "0 分钟"
        h, mm = divmod(m, 60)
        if h and mm:
            return f"{h} 小时 {mm} 分钟"
        if h:
            return f"{h} 小时"
        return f"{mm} 分钟"

    @classmethod
    def _is_variety(cls, genres):
        """题材里带综艺 / 真人秀 / 脱口秀等就算综艺。"""
        txt = " ".join(str(g) for g in (genres or []))
        return any(k in txt for k in cls._VARIETY_GENRES)

    @classmethod
    def _rank_key(cls, det, series_det=None):
        """归到「电影 / 剧集 / 综艺」，返回 (kind, key, 显示名)。

        播放记录里的 ItemName 是「剧名 - s01e01 - 集名」这种单集名，
        直接按它分组会把一部剧拆成一堆单集，封面还会变成单集截图。
        所以统一用详情的 SeriesId 归并；综艺靠剧集级 Genres 判断
        （单集条目本身没有题材）。
        """
        d = det or {}
        sd = series_det or {}
        if (d.get("Type") or "") == "Episode":
            sid = d.get("SeriesId") or d.get("ParentId") or d.get("Id")
            name = sd.get("Name") or d.get("SeriesName") or d.get("Name") or "未知剧集"
            if cls._is_variety(sd.get("Genres")):
                return "variety", "v:" + str(sid), name
            return "series", "s:" + str(sid), name
        name = d.get("Name") or "未知内容"
        if cls._is_variety(d.get("Genres")):
            return "variety", "v:" + str(d.get("Id")), name
        return "movie", "m:" + str(d.get("Id") or ""), name

    def _rank_entries(self, where, params, want=10, pool=60):
        """按「电影 / 剧集 / 综艺」聚合，按播放次数降序。

        每一项：{kind, name, plays, secs, item_id, series_id, which}
        双服合并：两台各自按自己的播放记录排序，详情也按各自实例取
        （ItemId 在两台不通用），最后同名同类合并成一行，播放次数/时长相加。
        """
        empty = {"movie": [], "series": [], "variety": []}
        try:
            tagged = []
            for w, rows in playback_merge.each(
                    f"SELECT ItemName, ItemId, COUNT(*) AS c, SUM(PlayDuration) AS d "
                    f"FROM PlaybackActivity {where} "
                    f"GROUP BY ItemName, ItemId ORDER BY c DESC LIMIT 120", params, q=query_db):
                for row in (rows or [])[:pool]:
                    tagged.append((w, row))
        except Exception as e:
            logger.warning(f"[榜单推送] 榜单查询失败: {e}")
            return empty
        if not tagged:
            return empty

        from concurrent.futures import ThreadPoolExecutor

        details = {}

        def fetch(pair):
            w, row = pair
            iid = str(playback_merge.cell(row, "ItemId", "") or "")
            with _use_which(w):
                return (w, iid), (self._lib_detail(iid) or {})
        try:
            with ThreadPoolExecutor(max_workers=8) as ex:
                for key, det in ex.map(fetch, tagged):
                    details[key] = det
        except Exception as e:
            logger.warning(f"[榜单推送] 详情并发失败，改为串行: {type(e).__name__}")
            for w, row in tagged:
                iid = str(playback_merge.cell(row, "ItemId", "") or "")
                with _use_which(w):
                    details[(w, iid)] = self._lib_detail(iid) or {}

        # 单集没有题材，得再取一次所属剧集才知道是不是综艺
        sids = set()
        for (w, _iid), d in details.items():
            if (d.get("Type") or "") == "Episode" and d.get("SeriesId"):
                sids.add((w, str(d.get("SeriesId"))))
        sdetails = {}
        if sids:
            def sfetch(pair):
                w, sid = pair
                with _use_which(w):
                    return pair, (self._lib_detail(sid) or {})
            try:
                with ThreadPoolExecutor(max_workers=8) as ex:
                    for key, sd in ex.map(sfetch, sorted(sids)):
                        sdetails[key] = sd
            except Exception as e:
                logger.warning(f"[榜单推送] 剧集详情失败: {type(e).__name__}")

        agg = {}
        for w, row in tagged:
            iid = str(playback_merge.cell(row, "ItemId", "") or "")
            det = details.get((w, iid)) or {}
            if det:
                kind, key, name = self._rank_key(
                    det, sdetails.get((w, str(det.get("SeriesId") or ""))))
            else:
                # 详情取不到就按播放记录里的名字兜底，把「剧 - s01e01 - 集名」切回剧名
                nm = str(playback_merge.cell(row, "ItemName", "") or "未知内容")
                if " - " in nm:
                    nm = nm.split(" - ")[0]
                kind, key, name = "series", "n:" + nm, nm
            # 两台 ItemId/SeriesId 各自独立，聚合键带台号，最后再按名字合并
            slot = agg.setdefault((w, key), {
                "kind": kind, "name": name, "item_id": iid,
                "plays": 0, "secs": 0,
                "series_id": det.get("SeriesId") or "", "which": w})
            slot["plays"] += int(playback_merge.cell(row, "c", 0) or 0)
            slot["secs"] += int(playback_merge.cell(row, "d", 0) or 0)
            if det.get("SeriesId"):
                slot["series_id"] = det["SeriesId"]

        # 同片多版本（4K / 1080p 两条 Movie）在 Emby 里是两个条目，
        # 两台里同一部片也各自独立：都按「类型 + 名称」合并成一行
        merged = {}
        for slot in agg.values():
            k2 = (slot["kind"], slot["name"])
            hit = merged.get(k2)
            if hit is None:
                merged[k2] = dict(slot)
                continue
            hit["plays"] += slot["plays"]
            hit["secs"] += slot["secs"]
            if not hit.get("series_id") and slot.get("series_id"):
                hit["series_id"] = slot["series_id"]
                hit["which"] = slot.get("which", 1)

        out = {"movie": [], "series": [], "variety": []}
        for slot in merged.values():
            if slot["kind"] in out:
                out[slot["kind"]].append(slot)
        for k in out:
            out[k].sort(key=lambda x: (-(x["plays"] or 0), -(x["secs"] or 0)))
            out[k] = out[k][:want]
        return out

    _STATS_SECTIONS = (("▎电影:", "movie"), ("▎剧集:", "series"), ("▎综艺:", "variety"))

    def _window_duration_seconds(self, start_dt, end_dt):
        """窗口 [start_dt, end_dt] 内按实际重叠秒数统计播放时长。

        原来直接按 DateCreated 所在日期把整条会话算给开始那天：一条 23:48 开播、
        播到次日 00:02 的记录会整条进前一天，第二天零点后的部分就漏掉了。
        这里回溯取边界附近的行，按 max(0, min(结束, 窗口末) - max(开始, 窗口初))
        裁剪后相加；未跨界的行与 SUM(PlayDuration) 结果一致。
        双服合并模式下两台各自裁剪后相加（口径一致）。
        """
        try:
            return playback_merge.window_duration(start_dt, end_dt, q=query_db)
        except Exception as e:
            logger.warning(f"[榜单推送] 时长窗口查询失败: {type(e).__name__}: {e}")
            return 0

    def build_stats_report(self, period="day"):
        """算出榜单文案 + 海报，返回 (caption, BytesIO|None)。

        三类各 10 条、每条两行，光文字就可能顶满 Telegram 图片说明的 1024 上限；
        超了就把完整榜放进 self._stats_extra_text，推送时补发一条纯文字。
        """
        where, params, span = self._stats_range(period)
        title = self._STATS_TITLES.get(period, "播放榜单")
        dual = playback_merge.dual_enabled()
        try:
            if dual:
                # 双服合并：两台次数/时长相加，活跃人数同名去重
                plays = playback_merge.sum_field(
                    f"SELECT COUNT(*) AS c FROM PlaybackActivity {where}", params, "c", q=query_db)
                dur = playback_merge.sum_field(
                    f"SELECT SUM(PlayDuration) AS c FROM PlaybackActivity {where}", params, "c", q=query_db)
                users = playback_merge.active_users(where, params, q=query_db)
            else:
                plays = (query_db(f"SELECT COUNT(*) AS c FROM PlaybackActivity {where}", params) or [{}])[0].get("c") or 0
                dur = (query_db(f"SELECT SUM(PlayDuration) AS c FROM PlaybackActivity {where}", params) or [{}])[0].get("c") or 0
                users = (query_db(f"SELECT COUNT(DISTINCT UserId) AS c FROM PlaybackActivity {where}", params) or [{}])[0].get("c") or 0
            if period == "day":
                # 日榜：把跨零点续播的会话按实际落入今天的秒数计算（双服各自裁剪后相加）
                _now = datetime.datetime.now()
                _sd = _now.replace(hour=0, minute=0, second=0, microsecond=0)
                dur = self._window_duration_seconds(_sd, _now)
        except Exception as e:
            logger.warning(f"[榜单推送] 统计失败: {e}")
            return None, None

        hours = round(float(dur) / 3600, 1)
        ranks = self._rank_entries(where, params, want=10)

        lines = [f"【{self._STATS_BRAND} {title}】", f"🕘 {span}", ""]
        has_any = False
        for sec_title, key in self._STATS_SECTIONS:
            slots = ranks.get(key) or []
            if not slots:
                continue
            has_any = True
            lines.append(sec_title)
            for i, s in enumerate(slots):
                lines.append(f"{i + 1}. {html.escape(str(s['name']))}")
                lines.append(f"播放次数: {s['plays']}  时长: {self._fmt_dur(s['secs'])}")
            lines.append("")
        if not has_any:
            lines += ["😴 这段时间没人看片，服务器很安静~", ""]
        lines.append(f"#{self._STATS_TAG.get(period, 'Ranks')}  "
                     f"{datetime.date.today().strftime('%Y-%m-%d')}")
        full = "\n".join(lines)

        self._stats_extra_text = ""
        if len(full) <= 1000:
            caption = full
        else:
            head = "\n".join(lines[:2] + ["", f"📊 {plays} 次播放 / 总时长 {hours} 小时 / {users} 人",
                                          "", "完整榜单见下一条消息 →"])
            caption = self._clip_caption(head, 1000)
            self._stats_extra_text = self._clip_caption(full, 3800)

        img = self._render_stats_poster(period, plays, hours, users, ranks, span)
        if img is None and HAS_PIL:
            # 兜底：新海报画不出来时退回旧版文字海报，至少别把通知丢了
            try:
                img = report_gen.generate_report(
                    "all", "week" if period == "week" else "yesterday")
            except Exception as e:
                logger.warning(f"[榜单推送] 海报生成失败: {e}")
        return caption, img

    def push_stats(self, period="day", chans=None):
        """把榜单推到「管理员私聊 + 选中的频道」，返回 (ok, 描述)。"""
        caption, img = self.build_stats_report(period)
        if not caption:
            return False, "统计失败"
        extra = getattr(self, "_stats_extra_text", "") or ""
        if chans is None:
            chans = self._cfg_json_list("stats_push_channels") or ["tg_channel"]
        img_bytes = self._img_bytes(img) if img is not None else None

        # 「tg_bot」= 会员 bot 的私聊，运营类推送一概不走（同 send_library）。
        # 剩下的只有企业微信，没配 corp 就当没勾。
        chans = [c for c in chans if str(c).strip().lower() != "tg_bot"]
        wc_sent = False
        if "wecom" in [str(c).strip().lower() for c in chans] and cfg.get("wecom_corpid"):
            try:
                if img_bytes:
                    self.send_photo("sys_notify", img_bytes, caption, platform="wecom")
                else:
                    self.send_message("sys_notify", caption, platform="wecom")
                if extra:
                    self.send_message("sys_notify", extra, platform="wecom")
                wc_sent = True
            except Exception as e:
                logger.warning(f"[榜单推送] 企业微信发送失败: {type(e).__name__}: {e}")

        sent_ch = 0
        last_err = ""
        targets = []
        if "tg_channel" in chans:
            targets = self.channel_targets("stats")
            for t in targets:
                ok, err = self.send_to_channel(t["chat_id"], caption, img_bytes)
                if ok:
                    sent_ch += 1
                    if extra:
                        # 榜单太长塞不进图片说明，补一条纯文字把完整榜发全
                        time.sleep(1)
                        self.send_to_channel(t["chat_id"], extra, None)
                else:
                    last_err = str(err or "")
                    logger.warning(f"[榜单推送] 频道 {t.get('name') or t['chat_id']} 发送失败: {err}")
        if sent_ch == 0 and not wc_sent:
            # 一个都没发出去就如实返回失败：调用方（定时推送）要据此不记「今日已推」
            if targets:
                return False, f"频道发送失败：{last_err or '未知错误'}"
            return False, "没有可用的榜单接收频道（通知频道里需勾上 stats）"
        logger.info(f"[榜单推送] {self._STATS_BRAND}{self._STATS_TITLES.get(period, period)} "
                    f"已发送（频道 {sent_ch} 个）")
        return True, f"已发送到 {sent_ch} 个频道"

    def _poster_art(self, slot):
        """榜单封面：电影取自身主图，剧集取所属剧集主图。

        以前先取「单集自己的 Primary」，那是视频帧截图，既丑又对不上剧，
        现在统一按剧集走。服务器没有 TMDB Key，就用 Emby 里已有的海报。
        """
        if not slot:
            return None
        try:
            # 合并榜里每项带着来源台号（ItemId 两台不通用），取图必须跟着切过去
            with _use_which(slot.get("which") or 1):
                if slot.get("kind") in ("series", "variety"):
                    sid = slot.get("series_id") or slot.get("item_id")
                    return self._download_emby_image(sid, "Primary")
                return self._download_emby_image(slot.get("item_id"), "Primary")
        except Exception:
            return None

    @staticmethod
    def _fit_text(text, font, maxw):
        """按像素宽度截断，避免中文名超出封面格。"""
        text = str(text or "")
        try:
            if font.getlength(text) <= maxw:
                return text
            while text and font.getlength(text + "…") > maxw:
                text = text[:-1]
            return text + "…"
        except Exception:
            return text[:8] + ("…" if len(text) > 8 else "")

    def _render_stats_poster(self, period, plays, hours, users, ranks, span):
        """画榜单海报：模糊封面打底 + 数据卡 + 电影/剧集/综艺 三栏封面墙。"""
        if not HAS_PIL:
            return None
        try:
            from PIL import Image, ImageDraw, ImageFont, ImageFilter
            from concurrent.futures import ThreadPoolExecutor
        except Exception:
            return None

        blocks = []
        for sec_title, key in self._STATS_SECTIONS:
            slots = (ranks or {}).get(key) or []
            if slots:
                blocks.append((sec_title.replace(":", ""), slots[:5]))

        W = 900
        HEAD, SEC_TITLE = 352, 78
        COLS, TW, TH, GAP = 5, 152, 214, 18
        ROW = TH + 68
        rows_of = lambda n: (n + COLS - 1) // COLS
        H = HEAD + sum(SEC_TITLE + rows_of(len(v)) * ROW for _, v in blocks) + 56
        H = max(H, 760)

        try:
            F = lambda n: ImageFont.truetype(FONT_PATH, n)
            f_tiny, f_small, f_mid, f_big = F(18), F(24), F(36), F(62)
            f_sec = F(28)
            if not FONT_PATH or not os.path.exists(FONT_PATH):
                logger.warning(f"[榜单推送] 字体不存在，中文会变方块: {FONT_PATH}")
        except Exception as e:
            logger.warning(f"[榜单推送] 字体加载失败（中文会变方块）: {type(e).__name__}: {e}")
            f_tiny = f_small = f_mid = f_big = f_sec = ImageFont.load_default()

        GOLD, TXT, DIM, CARD, DARK = (240, 190, 100), (240, 238, 242), (168, 163, 176), (26, 24, 32), (12, 11, 16)

        def rr(xy, color, radius=16):
            d.rounded_rectangle(xy, radius=radius, fill=color)

        # --- 底图：拿榜首封面模糊压暗 ---
        img = Image.new("RGB", (W, H), DARK)
        if blocks:
            lead = blocks[0][1][0]
            bg_id = lead.get("series_id") or lead.get("item_id")
            with _use_which(lead.get("which") or 1):
                bg_io = (self._download_emby_image(bg_id, "Backdrop")
                         or self._download_emby_image(bg_id, "Primary"))
            if bg_io is not None:
                try:
                    bg_io.seek(0)
                    im = Image.open(bg_io).convert("RGB")
                    sc = max(W / float(im.width), H / float(im.height))
                    im = im.resize((int(im.width * sc) + 1, int(im.height * sc) + 1), Image.LANCZOS)
                    l, t = (im.width - W) // 2, (im.height - H) // 2
                    img = im.crop((l, t, l + W, t + H)).filter(ImageFilter.GaussianBlur(16))
                    img = Image.blend(img, Image.new("RGB", (W, H), DARK), 0.66)
                except Exception:
                    img = Image.new("RGB", (W, H), DARK)

        d = ImageDraw.Draw(img)

        # --- 头部 ---
        d.text((48, 40), self._STATS_BRAND, font=f_small, fill=GOLD)
        d.text((48, 78), self._STATS_TITLES.get(period, "播放榜单"), font=f_big, fill=TXT)
        d.text((48, 156), span, font=f_tiny, fill=DIM)
        d.line([(48, 196), (W - 48, 196)], fill=(78, 74, 88), width=1)

        # --- 三个数据卡 ---
        cw = (W - 96 - 32) // 3
        for i, (val, lab) in enumerate([(plays, "总播放"), (hours, "总播放时长(时)"), (users, "活跃人数")]):
            x = 48 + i * (cw + 16)
            rr((x, 224, x + cw, 328), CARD, 18)
            d.text((x + 24, 242), str(val), font=f_mid, fill=GOLD)
            d.text((x + 24, 292), lab, font=f_tiny, fill=DIM)

        if not blocks:
            d.text((330, 400), "暂无播放记录", font=f_mid, fill=DIM)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=92)
            out.seek(0)
            return out

        x0 = (W - (COLS * TW + (COLS - 1) * GAP)) // 2
        y = HEAD
        for sec_title, slots in blocks:
            d.text((48, y), sec_title, font=f_sec, fill=GOLD)
            y += SEC_TITLE

            arts = {}

            def grab(slot):
                return id(slot), self._poster_art(slot)
            try:
                with ThreadPoolExecutor(max_workers=6) as ex:
                    for k, v in ex.map(grab, slots):
                        arts[k] = v
            except Exception:
                for slot in slots:
                    arts[id(slot)] = self._poster_art(slot)

            for i, slot in enumerate(slots):
                r, c = divmod(i, COLS)
                x, yy = x0 + c * (TW + GAP), y + r * ROW
                box = (x, yy, x + TW, yy + TH)
                art = arts.get(id(slot))
                placed = False
                if art is not None:
                    try:
                        art.seek(0)
                        im = Image.open(art).convert("RGB")
                        sc = max(TW / float(im.width), TH / float(im.height))
                        im = im.resize((int(im.width * sc) + 1, int(im.height * sc) + 1), Image.LANCZOS)
                        l, t = (im.width - TW) // 2, (im.height - TH) // 2
                        img.paste(im.crop((l, t, l + TW, t + TH)), (x, yy))
                        placed = True
                    except Exception:
                        placed = False
                if not placed:
                    rr(box, CARD, 14)
                    d.text((x + TW // 2 - 18, yy + TH // 2 - 12), "无图", font=f_tiny, fill=DIM)

                rr((x + 8, yy + 8, x + 44, yy + 40), (0, 0, 0), 10)
                d.text((x + 18, yy + 12), str(i + 1), font=f_tiny, fill=GOLD)

                nm = self._fit_text(slot.get("name"), f_tiny, TW - 2)
                d.text((x, yy + TH + 10), nm, font=f_tiny, fill=TXT)
                d.text((x, yy + TH + 38), f"{slot.get('plays')} 次", font=f_tiny, fill=GOLD)

            y += rows_of(len(slots)) * ROW

        out = io.BytesIO()
        img.save(out, format="JPEG", quality=92)
        out.seek(0)
        return out

    @staticmethod
    def _parse_stats_hhmm(raw):
        """解析 HH:MM；空值/非法值都返回 None（绝不补默认时间）。"""
        text = str(raw or "").strip()
        parts = text.split(":")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        if len(parts[0]) > 2 or len(parts[1]) != 2:
            return None
        hh, mm = int(parts[0]), int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        return hh, mm

    def _stats_next_wait(self, now=None):
        """返回距离下一个由用户设定时刻的秒数；未启用或未设定时间返回 None。"""
        if not cfg.get("stats_push_enable"):
            return None
        now = now or datetime.datetime.now()
        now_ts = now.timestamp()
        due_ts = []

        if cfg.get("stats_push_daily"):
            tm = self._parse_stats_hhmm(cfg.get("stats_push_day"))
            if tm is not None:
                target = now.replace(hour=tm[0], minute=tm[1], second=0, microsecond=0)
                ts = target.timestamp()
                if ts + 60 < now_ts:
                    target = target + datetime.timedelta(days=1)
                    ts = target.timestamp()
                due_ts.append(ts)

        if cfg.get("stats_push_weekly"):
            tm = self._parse_stats_hhmm(cfg.get("stats_push_week_time"))
            try:
                wd = int(cfg.get("stats_push_weekday") or 0)
            except Exception:
                wd = 0
            if tm is not None and 1 <= wd <= 7:
                target = now.replace(hour=tm[0], minute=tm[1], second=0, microsecond=0)
                delta = (wd - now.isoweekday()) % 7
                if delta == 0 and target.timestamp() + 60 < now_ts:
                    delta = 7
                if delta:
                    target = target + datetime.timedelta(days=delta)
                due_ts.append(target.timestamp())

        if not due_ts:
            return None
        return min(due_ts) - now_ts

    def _stats_push_once(self):
        """在设定时刻触发；发送成功才记「今日已推」，失败时在窗口内重试（最多 60 秒），不提前、不用默认值。"""
        if not cfg.get("stats_push_enable"):
            return
        now = datetime.datetime.now()
        now_ts = now.timestamp()
        today = now.strftime("%Y-%m-%d")

        def _due(time_raw, weekday=None):
            tm = self._parse_stats_hhmm(time_raw)
            if tm is None:
                return False
            if weekday is not None and now.isoweekday() != weekday:
                return False
            target = now.replace(hour=tm[0], minute=tm[1], second=0, microsecond=0)
            delta = now_ts - target.timestamp()
            return 0 <= delta <= 60

        def _fire(period, state_key, title):
            """推一次并只在成功后记账；失败时窗口内 loop 会再次进来重试。"""
            if self._lib_state(state_key) == today:
                return
            ok, msg = False, ""
            try:
                ok, msg = self.push_stats(period)
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
            if ok:
                self._lib_set_state(state_key, today)
            else:
                logger.warning(f"[榜单推送] {title}未发送成功（窗口内重试）: {msg}")

        if cfg.get("stats_push_daily") and _due(cfg.get("stats_push_day")):
            _fire("day", "stats_day_done", "日榜")

        if cfg.get("stats_push_weekly"):
            try:
                wd = int(cfg.get("stats_push_weekday") or 0)
            except Exception:
                wd = 0
            if 1 <= wd <= 7 and _due(cfg.get("stats_push_week_time"), wd):
                _fire("week", "stats_week_done", "周榜")

    def _cmd_now(self, cid, platform):
        ws = _allowed_whichs(cid)
        blocks, got_any = [], False
        try:
            for w in ws:
                host, key = _emby_conn(w)
                if not host or not key:
                    continue
                try:
                    res = requests.get(f"{host}/emby/Sessions?api_key={key}", timeout=5)
                    sessions = [s for s in res.json() if s.get("NowPlayingItem")]
                except Exception:
                    continue
                got_any = True
                if not sessions:
                    continue
                title = f"🟢 <b>当前正在播放 ({len(sessions)} 人)</b>"
                if len(ws) > 1:
                    title += f" · {_which_cn(w)}"
                msg = title + "\n\n"
                for s in sessions:
                    item = s.get('NowPlayingItem', {})
                    name = item.get('Name', '未知')
                    if item.get("Type") == "Episode" and item.get("SeriesName"):
                        name = f"《{item.get('SeriesName')}》 {name}"
                    elif item.get("Type") == "Movie":
                        name = f"《{name}》"

                    client = s.get("Client", "未知端")
                    username = s.get('UserName', '未知用户')

                    play_state = s.get('PlayState', {})
                    pos_ticks = play_state.get('PositionTicks', 0)
                    run_ticks = item.get('RunTimeTicks', 1) or 1
                    pct = int((pos_ticks / run_ticks) * 100)
                    pct = min(max(pct, 0), 100)

                    filled = int(pct / 10)
                    bar = "█" * filled + "⚪️" * (10 - filled)

                    msg += f"👤 <b>{username}</b> ({client})\n📺 {name}\n⏳ <code>[{bar}] {pct}%</code>\n\n"
                blocks.append(msg.strip())
            if not blocks:
                if not got_any:
                    return self.send_message(cid, "❌ 连接失败", platform=platform)
                return self.send_message(cid, "🟢 当前无人在看", platform=platform)
            self.send_message(cid, "\n\n".join(blocks), platform=platform)
        except: self.send_message(cid, "❌ 连接失败", platform=platform)

    def _cmd_recent(self, cid, platform):
        try:
            rows = query_db("SELECT UserId, ItemName, DateCreated FROM PlaybackActivity ORDER BY DateCreated DESC LIMIT 10")
            if not rows: return self.send_message(cid, "📭 无记录", platform=platform)
            
            msg = "📜 <b>最近播放记录 (Top 10)</b>\n\n"
            for r in rows:
                date = r['DateCreated'][5:16].replace('T', ' ')
                name = self._get_username(r['UserId'])
                item_name = r['ItemName'].replace(' - ', ' ')
                msg += f"▫️ <code>{date}</code> | 👤 <b>{name}</b> > {item_name}\n"
            self.send_message(cid, msg.strip(), platform=platform)
        except Exception as e: 
            self.send_message(cid, f"❌ 查询失败", platform=platform)

    def _cmd_check(self, cid, platform):
        ws = _allowed_whichs(cid)
        blocks, got_any = [], False
        for w in ws:
            host, key = _emby_conn(w)
            if not host or not key:
                continue
            start = time.time()
            try:
                res = requests.get(f"{host}/emby/System/Info?api_key={key}", timeout=5)
                if res.status_code != 200:
                    continue
                info = res.json()
                got_any = True
                delay = int((time.time()-start)*1000)
                version = info.get('Version', '未知')
                os_name = info.get('OperatingSystem', '未知')

                movie_count = series_count = ep_count = 0
                try:
                    c_res = requests.get(f"{host}/emby/Items/Counts?api_key={key}", timeout=3).json()
                    movie_count = c_res.get('MovieCount', 0)
                    series_count = c_res.get('SeriesCount', 0)
                    ep_count = c_res.get('EpisodeCount', 0)
                except: pass

                active_users = 0
                try:
                    s_res = requests.get(f"{host}/emby/Sessions?api_key={key}", timeout=3).json()
                    active_users = len([s for s in s_res if s.get("NowPlayingItem")])
                except: pass

                head = "📡 <b>Emby 服务器状态探针</b>"
                if len(ws) > 1:
                    head += f" · {_which_cn(w)}"
                msg = (f"{head}\n\n"
                       f"🟢 <b>运行状态</b>：在线 (响应延迟: {delay}ms)\n"
                       f"🏷️ <b>系统版本</b>：Emby Server {version}\n"
                       f"💻 <b>宿主环境</b>：{os_name}\n\n"
                       f"📊 <b>媒体库容量</b>\n"
                       f"🎬 电影：{movie_count} 部\n"
                       f"📺 剧集：{series_count} 部 (共 {ep_count} 集)\n\n"
                       f"👥 <b>当前活跃</b>：{active_users} 人正在观看")

                try:
                    raw_url_str = cfg.get("emby_public_url", "")
                    routes = []
                    try:
                        parsed = json.loads(raw_url_str)
                        if isinstance(parsed, list): routes = parsed
                    except:
                        if raw_url_str: routes = [{"name": "默认主线路", "url": raw_url_str}]

                    if routes:
                        msg += "\n\n🌐 <b>公网节点延迟测速</b>\n"
                        for r in routes:
                            r_name = r.get("name", "未命名线路")
                            r_url = r.get("url", "").rstrip('/')
                            if r_url:
                                try:
                                    r_start = time.time()
                                    requests.get(f"{r_url}/web/favicon.ico", timeout=3, verify=False)
                                    r_delay = int((time.time() - r_start) * 1000)
                                    icon = "🟢" if r_delay < 100 else ("🟡" if r_delay < 300 else "🔴")
                                    msg += f"{icon} {r_name}: {r_delay}ms\n"
                                except:
                                    msg += f"🔴 {r_name}: 超时/离线\n"
                except Exception as e:
                    logger.error(f"Route ping error in bot check: {e}")

                blocks.append(msg.strip())
            except Exception:
                continue
        if blocks:
            self.send_message(cid, "\n\n".join(blocks), platform=platform)
        else:
            self.send_message(cid, "❌ 离线或无法连接到服务器", platform=platform)

    def _cmd_help(self, cid, platform):
        msg = ("🤖 <b>EmbyPulse 智能助理指南</b>\n\n"
               "📊 <b>数据报表指令</b>\n"
               "/stats - 获取今日播放大盘与用户排行\n"
               "/weekly - 获取本周全站数据周报\n"
               "/monthly - 获取本月活跃度月报\n"
               "/yearly - 获取年度全景总结数据\n\n"
               "🎬 <b>媒体库与状态指令</b>\n"
               "/now - 查看当前服务器有谁正在播放\n"
               "/latest - 获取最近新入库的 8 部影视剧\n"
               "/recent - 查看本站最近的 10 条播放历史\n"
               "/search [关键词] - 搜索影视资源并获取直达链接\n\n"
               "🛠 <b>系统管理指令</b>\n"
               "/check - 测试 Emby 服务器连通性与测速探针\n"
               "/help - 获取本帮助菜单")
        self.send_message(cid, msg.strip(), platform=platform)

class EmbyPulseOrchestrator:
    def __init__(self):
        self.daemon = SystemDaemon()
        self.notifier = NotificationBot()
        self.daemon.notifier = self.notifier
        
    def start(self):
        self.daemon.start()
        self.notifier.start()
        
    def stop(self):
        self.daemon.stop()
        self.notifier.stop()
        
    def push_now(self, user_id, period, theme):
        return self.notifier._cmd_stats("sys_notify", period, platform="all")

    def push_stats(self, period="day"):
        return self.notifier.push_stats(period)
        
    def add_library_task(self, item):
        self.daemon.add_library_task(item)
        
    def push_playback_event(self, data, action="start"):
        bus.publish("webhook.received", f"playback.{action}", data)

    def _handle_message(self, text, cid, platform="tg"):
        self.notifier._handle_message(text, cid, platform)

    def _handle_callback(self, cq):
        self.notifier._handle_callback(cq)

    def send_ops_message(self, chat_id, text, parse_mode="HTML", reply_markup=None, platform="all"):
        """任务执行状态通知专用通道（运营 bot，不回落会员主 bot）。"""
        self.notifier.send_ops_message(chat_id, text, parse_mode, reply_markup, platform)

    def send_message(self, chat_id, text, parse_mode="HTML", reply_markup=None, platform="all", token=None):
        self.notifier.send_message(chat_id, text, parse_mode, reply_markup, platform, token)

    def send_private(self, chat_id, text, parse_mode="HTML", reply_markup=None) -> bool:
        """给单个用户私聊并回报成败（追剧提醒 / 退群宽限提醒据此决定是否记账）。"""
        return self.notifier.send_private(chat_id, text, parse_mode, reply_markup)

    def send_photo(self, chat_id, photo_io, caption, parse_mode="HTML", reply_markup=None, platform="all", wecom_photo_io=None):
        self.notifier.send_photo(chat_id, photo_io, caption, parse_mode, reply_markup, platform, wecom_photo_io)

bot = EmbyPulseOrchestrator()