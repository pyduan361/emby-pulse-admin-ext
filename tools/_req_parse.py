#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Emby 访问日志解析核心（v3）。

设计要点：
1. 一行日志拆成「请求行」与「响应行」两类，按 span ID 配对，
   请求行出 IP/UA/URL，响应行出耗时/状态码，合并后才完整。
2. 不做 URL 切分（响应行 URL 里含逗号和空格），直接在整行上做特征提取。
3. Emby 在日志里插了零宽水印字符，必须先清洗，否则正则和主键全部失效。
4. 归因不押在 UserId 上，走降级链：uid → device_id → ip。因此 uid 的
   召回率直接决定「有多少流量能落到具体账号」，v3 把 uid 的抽取口径
   从「只认 ?UserId=」扩到日志里实际出现的四种形态（见 UID_* 注释）。
5. 孤儿响应（只有 Response 行、没有请求行）占两成以上，天生缺 UA/DeviceId。
   v3 用「同 uid / 同设备 / 同 IP（限时）」三类缓存把它补回来，并把
   补全来源写进 ua_src / uid_src，供上层区分「查到的」与「推断的」。

对外只保证 parse_line() 与 iter_records() 两个入口的字段稳定。
"""
import re
import time
import urllib.parse
from collections import Counter

ZW = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u200e\u200f\ufeff\u2060"))

HEAD = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}):\d{2}\.\d+ \w+ "
    r"(?P<svc>[A-Za-z]+)-(?P<span>[A-Z0-9]+:\d+): http/1\.1 (?P<rest>.*)$")

VERB_REQ = re.compile(r"^(GET|POST|PUT|DELETE|HEAD|OPTIONS) (.*)$")
VERB_RESP = re.compile(r"^Response (?P<code>\d+) to (?P<ip>\S+?)\. "
                       r"Time: (?P<ms>\d+)ms\. (?P<body>.*)$")

IP_SRC = re.compile(r"Source Ip: ([\d\.:a-fA-F]+)")
IP_XFF = re.compile(r"X-(?:Real-IP|Forwarded-For)=([\d\.]+)", re.I)
UA_A = re.compile(r"UserAgent: ([^,\r\n]+)")
UA_B = re.compile(r"User-Agent=([^,\r\n]+)")

# ---- UserId 的四种真实形态（v2 只认第一种，实测漏掉约一半） ----
#   1) 查询参数：/Items?UserId=xxx / &UserId=xxx（大小写不定）
#   2) 路径段  ：/Users/<uid>/Items、/emby/Users/<uid>/FavoriteItems/123
#   3) 授权头  ：X-Emby-Authorization: MediaBrowser UserId="xxx", Client="..."
#   4) 裸参数  ：UserId=xxx（无 ? & 前缀，出现在请求体/响应体尾部）
# 统一要求 8~40 位字母数字（Emby 是 32 位小写 hex，但兼容大写与短 ID），
# 且必须含至少一个数字：`/Users/AuthenticateByName` 这种接口名同样满足
# 「字母数字 8~40 位」，不排除就会把一次匿名登录记成账号 AuthenticateByName。
UID_Q = re.compile(r"[?&]userid=([A-Za-z0-9\-]{8,40})", re.I)
UID_P = re.compile(r"/users/(?=[A-Za-z0-9]*\d)([A-Za-z0-9]{8,40})(?=[/?#.\s]|$)", re.I)
UID_H = re.compile(r"X-Emby-UserId\s*[=:]\s*\"?([A-Za-z0-9\-]{8,40})", re.I)
UID_AUTH = re.compile(r"UserId\s*=\s*\"([A-Za-z0-9\-]{8,40})\"", re.I)
UID_BARE = re.compile(r"(?<![A-Za-z])UserId\s*=\s*\"?([A-Za-z0-9\-]{16,40})", re.I)

DID_HDR = re.compile(r"X-Emby-Device-?Id\s*[=:]\s*\"?([A-Za-z0-9\-_]{6,64})", re.I)
DID_AUTH = re.compile(r"DeviceId\s*=\s*\"([A-Za-z0-9\-_]{6,64})\"", re.I)
DID_Q = re.compile(r"[?&]deviceid=([A-Za-z0-9\-_]{6,64})", re.I)
DID_ANY = re.compile(r"Device-?Id[=\"]+([A-Za-z0-9\-_]{6,64})", re.I)

IID_NUM = re.compile(r"/videos/(\d+)")
IID_ITEM = re.compile(r"/[Ii]tems/(\d+)")
IID_HEX = re.compile(r"/[Ii]tems/([a-f0-9]{32})")
UA_PARTS = re.compile(r"^(?P<n>.+?)[/ ]v?(?P<v>\d[\w\.\-]*)(?:[ (;]|$)")

# 缓存有效期：同一出口在 5 分钟内换播放器的概率极低，
# 超过 5 分钟仍拿旧 UA 去补，等于把上一台设备算到这一条上。
CACHE_TTL = 300

# 孤儿响应的观察窗：Emby 常把「内部服务的响应行」写在「带 UA 的请求行」之前，
# 直接产出就永远补不到。压 3 分钟再放行，等同一账号/同一出口的下一条请求。
HOLD_SEC = 180

# 上游依赖失败：访问日志只有耗时，耗时花在哪儿要靠这几类行定位。
# Emby 拉 strm / 探测媒体时会同步外呼内容源；源一卡，请求就整段挂住，
# 最后表现为「某个用户 20 秒后 500」，看起来像用户在刷。必须单独归因。
UP_CONN = re.compile(
    r"Error HttpClient: Connection to (https?://[^\s]+?) (timed out|failed)", re.I)
UP_PROBE = re.compile(
    r"Error MediaProbeManager: Error running Ffprobe\b.*?\"(https?://[^\"]+)\"")
# 启动行只用来记「刚才在探哪个源」，本身不计数；它永远带 URL，
# 而失败行有时不带，两者配合才能把裸失败归到正确的源上。
UP_EXEC = re.compile(
    r"ProcessRun 'ffprobe' Execute:.*?-i \"(https?://[^\"]+)\"")
UP_SLOW = re.compile(r"Http response \w+ from (https?://[^\s]+?) after (\d+)ms")
UP_NETLOC = re.compile(r"^https?://([^/?#]+)")

_EP = {}


def clean(s):
    return s.translate(ZW) if s else ""


def _epoch(ts):
    """'2026-12-11 21:35:05.953' -> epoch，按分钟缓存避免逐行 strptime。"""
    m = ts[:16]
    v = _EP.get(m)
    if v is None:
        try:
            v = time.mktime(time.strptime(m, "%Y-%m-%d %H:%M"))
        except Exception:
            v = 0.0
        if len(_EP) > 20000:      # 长跑进程防内存膨胀
            _EP.clear()
        _EP[m] = v
    return v


def parse_ua(raw):
    """'Hills Windows/1.7.2 (windows; ...)' -> ('Hills Windows', '1.7.2')"""
    if not raw:
        return "未知", ""
    ua = re.sub(r"\s+", " ", urllib.parse.unquote(raw.strip()))
    m = UA_PARTS.match(ua)
    if m:
        return m.group("n")[:40], m.group("v")[:16]
    return ua[:40], ""


def classify(path):
    p = path.lower()
    if "/videos/" in p or "/audio/" in p:
        return "拉流"
    if "/user_usage_stats/" in p:
        return "面板查询"
    if "/sessions/playing" in p:
        return "进度上报"
    if "/danmu/" in p:
        return "弹幕"
    if "/authenticate" in p or "/auth/" in p:
        return "鉴权"
    if "/images/" in p or "maxwidth" in p:
        return "封面图"
    if "/users/" in p and "/items" in p:
        return "条目列表"
    if "/items/" in p:
        return "条目详情"
    if "/system/" in p:
        return "系统接口"
    if "/users/" in p:
        return "账号接口"
    return "其他"


def _path_of(body):
    b = (body or "").strip()
    if ". Headers: " in b:
        b = b.split(". Headers: ", 1)[0]
    return b.rstrip().rstrip(".")


def _pick(patterns, text):
    """按优先级取第一个命中的 (值, 来源标签)。"""
    for pat, src in patterns:
        m = pat.search(text)
        if m:
            return m.group(1), src
    return "", ""


UID_PATS = ((UID_Q, "query"), (UID_H, "hdr"), (UID_P, "path"),
            (UID_AUTH, "auth"), (UID_BARE, "bare"))
DID_PATS = ((DID_HDR, "hdr"), (DID_AUTH, "auth"), (DID_Q, "query"),
            (DID_ANY, "any"))


def _features(text):
    """从整行提取可归因特征，返回 (uid, did, iid, uid_src, did_src)。"""
    uid, uid_src = _pick(UID_PATS, text)
    did, did_src = _pick(DID_PATS, text)
    m = IID_NUM.search(text) or IID_ITEM.search(text) or IID_HEX.search(text)
    iid = m.group(1) if m else ""
    return uid, did, iid, uid_src, did_src


def parse_line(line):
    """解析单行，返回 dict 或 None。kind = 'req' | 'resp'

    字段说明（下游只需认这几个）：
      uid/did/iid  归因键；uid_src/did_src 记录是从查询串、路径还是请求头拿到的
      name/ver     播放器名与版本；ua_src='req' 表示来自本行，其余为缓存补全
      orphan       只有响应行、没有请求行
      inferred     本行有字段是推断补全的（值为来源列表）
    """
    line = clean(line.rstrip("\r\n"))
    m = HEAD.match(line)
    if not m:
        return None
    ts, span, rest = m.group("ts"), m.group("span"), m.group("rest")
    uid, did, iid, uid_src, did_src = _features(line)

    if rest.startswith("Response "):
        r = VERB_RESP.match(rest)
        if not r:
            return None
        path = _path_of(r.group("body"))
        return {
            "kind": "resp", "ts": ts, "span": span,
            "ip": clean(r.group("ip")), "ms": int(r.group("ms")),
            "code": int(r.group("code")), "path": path,
            "cls": classify(path), "uid": uid, "did": did, "iid": iid,
            "uid_src": uid_src, "did_src": did_src,
            "ua": "", "name": "", "ver": "", "ua_src": "",
            "orphan": False, "inferred": [],
        }

    r = VERB_REQ.match(rest)
    if not r:
        return None
    body = r.group(2)
    if ". " in body:
        path, hdr = body.split(". ", 1)
    else:
        path, hdr = body.rstrip("."), ""
    m_ip = IP_XFF.search(hdr) or IP_XFF.search(body) or IP_SRC.search(hdr) or IP_SRC.search(body)
    ip = m_ip.group(1) if m_ip else ""
    if ip.startswith(("127.", "10.", "192.168.")):   # 反代自身地址不具区分力
        m_src = IP_SRC.search(hdr) or IP_SRC.search(body)
        ip = m_src.group(1) if m_src else ip
    m_ua = UA_A.search(hdr) or UA_B.search(hdr) or UA_B.search(body)
    name, ver = parse_ua(m_ua.group(1) if m_ua else "")
    return {
        "kind": "req", "ts": ts, "span": span, "ip": clean(ip),
        "ms": 0, "code": 0, "path": path, "cls": classify(path),
        "uid": uid, "did": did, "iid": iid,
        "uid_src": uid_src, "did_src": did_src,
        "ua": (m_ua.group(1).strip() if m_ua else ""),
        "name": name, "ver": ver,
        "ua_src": "req" if m_ua else "",
        "orphan": False, "inferred": [],
    }


def upstream_of(line):
    """识别「上游依赖」事件，返回 (kind, host, ms) 或 None。

    kind 取值固定四种，对应可采取的处置动作：
      源超时   内容源读不回来（ffprobe 或拉流卡死），要查源站
      源失败   建连即失败，源站不可达
      探测失败 ffprobe 拉不动源，Emby 拿不到媒体信息，用户侧表现为「打不开」
      外呼变慢 上游回得慢但没失败，纯粹的同步阻塞
    """
    if "HttpClient" not in line and "MediaProbeManager" not in line:
        return None
    m = UP_CONN.search(line)
    if m:
        host = UP_NETLOC.match(m.group(1))
        if host:
            kind = "源超时" if m.group(2).lower() == "timed out" else "源失败"
            return kind, host.group(1).lower(), 0
    m = UP_PROBE.search(line)
    if m:
        host = UP_NETLOC.match(m.group(1))
        if host:
            return "探测失败", host.group(1).lower(), 0
    m = UP_SLOW.search(line)
    if m:
        host = UP_NETLOC.match(m.group(1))
        ms = int(m.group(2))
        if host and ms >= 1500:     # 阈值实测：800ms 会把 tmdb 元数据刷成噪声，1500 只留真阻塞
            return "外呼变慢", host.group(1).lower(), ms
    return None


def _secs(line):
    """取行首时间的秒级 epoch，用于判断两条日志是不是同一次故障。"""
    try:
        return time.mktime(time.strptime(line[:19], "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


class Ctx:
    """补全缓存：给孤儿响应找「这台设备刚才是哪个播放器」。

    三张表按证据强度排序，补全时严格按 uid → did → ip 取：
      uid  同一账号最近用过的播放器，证据最强（NAT 下也成立）
      did  同一设备最近用过的播放器，强（设备唯一）
      ip   同一出口最近用过的播放器，弱（NAT/热点会串人），带 TTL
    只有 ip 这一级会被标记为推断，其余两级视为「查到的」。
    """

    def __init__(self, ttl=CACHE_TTL):
        self.ttl = ttl
        self.uid = {}
        self.did = {}
        self.ip = {}
        self.hit = Counter()

    def learn(self, r):
        if not r.get("name") or r["name"] == "未知":
            return
        t = _epoch(r["ts"])
        rec = (r["name"], r.get("ver") or "", r.get("did") or "", t)
        if r.get("uid"):
            self.uid[r["uid"]] = rec
        if r.get("did"):
            self.did[str(r["did"])] = rec
        if r.get("ip"):
            self.ip[r["ip"]] = rec

    def fill(self, r):
        """就地补全 UA/设备/IP，返回补全来源列表（空表示没补到）。"""
        if r.get("name") and r["name"] != "未知":
            return []
        t = _epoch(r["ts"])
        got = []
        src = None
        for key, table, tag, weak in (
                (r.get("uid"), self.uid, "uid", False),
                (str(r["did"]) if r.get("did") else "", self.did, "did", False),
                (r.get("ip"), self.ip, "ip", True)):
            if not key:
                continue
            v = table.get(key)
            if not v:
                continue
            if weak and t and v[3] and abs(t - v[3]) > self.ttl:
                continue                      # 过期样本不拿来猜
            src = (v, tag, weak)
            break
        if src:
            v, tag, weak = src
            r["name"], r["ver"] = v[0], v[1]
            r["ua_src"] = "%s-cache" % tag
            if not r.get("did") and v[2]:
                r["did"], r["did_src"] = v[2], "%s-cache" % tag
                got.append("did")
            if weak:
                r.setdefault("inferred", []).append("ua:%s" % tag)
            self.hit[tag] += 1
        return got


def iter_records(lines, st=None, up=None):
    """流式配对：逐行读入，产出已发生的请求记录。

    pending 只保留「已收到请求行、还没等到响应」的条目；hold 只保留
    「孤儿响应、还没补到播放器」的条目，且最长压 HOLD_SEC 秒。两者都与
    并发数同阶，不随日志量增长，线上可直接跑。

    为什么孤儿响应要压一会儿：Emby 把内部服务的响应行写在前面、真正带 UA
    的请求行写在后面，先产出就永远补不到。压 3 分钟再放行，既能等到同一
    出口/同一账号的下一条请求，又不会把无关流量串到一起。

    up 不为 None 时，顺带把上游依赖失败事件追加进去，
    格式 (分钟, host, kind, ms)。
    """
    if st is None:
        st = {}

    pending = {}
    hold = []
    ctx = Ctx()
    probe_host = ""      # 上一条带 URL 的探测目标，给不带 URL 的失败兜底
    last_up_at = 0.0
    now_ep = 0.0

    def _finalize(rec):
        if rec["name"] and rec["name"] != "未知":
            st["orfix_ua"] = st.get("orfix_ua", 0) + 1
        else:
            st["orfix_none"] = st.get("orfix_none", 0) + 1
        return rec

    def _due(limit_ep=None):
        """到期（或 force）的挂起项，按时间顺序吐出。"""
        out = []
        for h in list(hold):
            t = _epoch(h["ts"])
            if limit_ep is None or not t or limit_ep - t >= HOLD_SEC:
                hold.remove(h)
                out.append(_finalize(h))
        return out

    def _match(rec):
        """有新样本进来时，试着把挂起项补上播放器。"""
        out = []
        for h in list(hold):
            if not ((rec.get("uid") and h.get("uid") == rec["uid"]) or
                    (rec.get("ip") and h.get("ip") == rec["ip"])):
                continue
            ctx.fill(h)
            if h["name"] and h["name"] != "未知":
                hold.remove(h)
                out.append(_finalize(h))
        return out

    for line in lines:
        st["lines"] = st.get("lines", 0) + 1
        rec = parse_line(line)
        if not rec:
            t = clean(line)
            u = upstream_of(t) if up is not None else None
            if up is not None and not u and "ProcessRun 'ffprobe' Execute" in t:
                mx = UP_EXEC.search(t)
                mh = UP_NETLOC.match(mx.group(1)) if mx else None
                if mh:
                    probe_host = mh.group(1).lower()
            if u:
                # 时间只取到分钟：上游故障是分钟级的，秒级精度没有意义，
                # 反而让主键爆炸
                up.append((t[:16], u[1], u[0], u[2]))
                st["upstream"] = st.get("upstream", 0) + 1
                last_up_at = _secs(t)
                # 只有「探测/超时」能当探测目标的依据；「外呼变慢」可能是
                # 图像或元数据服务，拿它兜底会把锅甩给 tmdb。
                if u[0] in ("探测失败", "源超时", "源失败"):
                    probe_host = u[1]
            elif up is not None and "Error in ffprobe" in t:
                # PlaybackInfo 内部探测失败时只留这一行，不带 URL。
                # 不补的话，朴坊那类「条目详情卡 17 秒」永远归不到源站头上。
                # 2 秒内已有带 URL 的同类失败就跳过，避免同一次故障数两遍。
                now = _secs(t)
                if now - last_up_at > 2:
                    up.append((t[:16], probe_host or "unknown-source", "探测失败", 0))
                    st["upstream"] = st.get("upstream", 0) + 1
                    last_up_at = now
            elif "SessionManager: Playback progress" in t:
                st["biz_play"] = st.get("biz_play", 0) + 1
            elif " Error " in t:
                st["biz_err"] = st.get("biz_err", 0) + 1
            else:
                st["biz_other"] = st.get("biz_other", 0) + 1
            continue
        st["parsed"] = st.get("parsed", 0) + 1

        if rec["uid"]:
            st["uid_" + rec["uid_src"]] = st.get("uid_" + rec["uid_src"], 0) + 1

        # 时间前进后，先把过了观察窗的挂起项放走（保持产出大致有序）
        ep = _epoch(rec["ts"])
        if ep and ep > now_ep:
            now_ep = ep
            for h in _due(limit_ep=now_ep):
                yield h

        if rec["kind"] == "req":
            st["req"] = st.get("req", 0) + 1
            old = pending.pop(rec["span"], None)
            if old:                       # 同 span 重复请求行，先结算旧的
                st["orphan_req"] = st.get("orphan_req", 0) + 1
                old["paired"] = False
                ctx.fill(old)
                yield old
            if rec["name"] and rec["name"] != "未知":
                ctx.learn(rec)
            else:
                ctx.fill(rec)
            for h in _match(rec):
                yield h
            pending[rec["span"]] = rec
            continue

        st["resp"] = st.get("resp", 0) + 1
        q = pending.pop(rec["span"], None)
        if q:
            st["paired"] = st.get("paired", 0) + 1
            q["ms"] = rec["ms"]
            q["code"] = rec["code"]
            q["uid"] = q["uid"] or rec["uid"]
            q["did"] = q["did"] or rec["did"]
            q["iid"] = q["iid"] or rec["iid"]
            q["ip"] = q["ip"] or rec["ip"]
            q["cls"] = q["cls"] or rec["cls"]
            q["paired"] = True
            # 请求行没解析出 uid，但响应行 URL 里带 /Users/<uid>/ 的情况
            # 很常见（Emby 只在响应侧回显完整 URL），这里合并后按路径口径记账。
            if not q.get("uid_src"):
                q["uid_src"] = rec.get("uid_src", "")
            ctx.learn(q)
            for h in _match(q):
                yield h
            yield q
        else:
            st["orphan_resp"] = st.get("orphan_resp", 0) + 1
            # 孤儿响应：Emby 对 ImageService/ItemService 这类内部调用只记
            # 「Response 500 to <ip> ... GET <url>」，根本不打请求行，
            # 所以这条记录天生没有 UA / UserId。
            # 不直接判「未知」：先压进 hold，等同一账号/同一出口的下一条请求
            # 把播放器补上；URL 里带 /Users/<uid>/ 的还能直接拿到 uid。
            rec["orphan"] = True
            rec["paired"] = False
            if not (rec["name"] and rec["name"] != "未知"):
                rec["name"], rec["ver"] = "", ""
            if rec["uid"]:
                st["orfix_uid"] = st.get("orfix_uid", 0) + 1
            # 自己就是样本（带 UA）的不用等；否则挂起观察
            if rec["name"]:
                yield rec
            else:
                hold.append(rec)

    for q in pending.values():
        st["orphan_req"] = st.get("orphan_req", 0) + 1
        q["paired"] = False
        ctx.fill(q)
        yield q
    for h in _due():
        yield h


def merge(lines):
    """批量版：把流式结果收成 list，并返回 (records, stat)。"""
    st = {"lines": 0, "parsed": 0, "req": 0, "resp": 0, "paired": 0,
          "orphan_req": 0, "orphan_resp": 0,
          "biz_play": 0, "biz_err": 0, "biz_other": 0}
    records = list(iter_records(lines, st))
    return records, st


def summarize(records, st):
    """把记录汇总成一份回放报告。"""
    out = []
    n = len(records)

    # 归因降级链
    a_uid = [r for r in records if r.get("uid")]
    a_did = [r for r in records if not r.get("uid") and r.get("did")]
    a_ip = [r for r in records if not r.get("uid") and not r.get("did") and r.get("ip")]
    a_no = [r for r in records if not r.get("uid") and not r.get("did") and not r.get("ip")]

    cls = Counter(r["cls"] for r in records)
    names = Counter((r["name"] or "未知") for r in records if r["name"])
    vers = Counter("%s %s" % (r["name"], r["ver"]) for r in records
                   if r["name"] and r["ver"])
    minutes = Counter(r["ts"][:16] for r in records)
    slow = [r for r in records if r["ms"] >= 3000]
    errs = [r for r in records if r["code"] >= 500]
    usrc = Counter(r.get("uid_src") or "无" for r in records)
    asrc = Counter(r.get("ua_src") or "无" for r in records)

    # 孤儿响应的时间分布：确认是不是样本截断导致
    orphan_ts = sorted(r["ts"] for r in records if not r.get("paired"))
    orphan_head = 0
    if orphan_ts:
        start = orphan_ts[0]
        orphan_head = sum(1 for t in orphan_ts if t[:16] == start[:16])

    # 独立 actor 数（按降级链取键）
    actors = set()
    for r in records:
        if r.get("uid"):
            actors.add("u:" + r["uid"])
        elif r.get("did"):
            actors.add("d:" + r["did"])
        elif r.get("ip"):
            actors.add("i:%s|%s" % (r["ip"], r["name"] or "?"))
        else:
            actors.add("x:无")

    return {
        "records": n, "stat": st,
        "uid": len(a_uid), "did": len(a_did), "ip": len(a_ip), "none": len(a_no),
        "actors": len(actors),
        "cls": cls, "names": names, "vers": vers,
        "minutes": minutes, "slow": len(slow), "errs": len(errs),
        "orphan_head": orphan_head, "orphan_total": st["orphan_req"] + st["orphan_resp"],
        "uid_src": usrc, "ua_src": asrc,
    }


def report(s, fname=""):
    st = s["stat"]
    n = s["records"] or 1
    pct = lambda a, b: (a * 100.0 / b) if b else 0.0
    L = []
    A = L.append

    A("=== Emby 日志离线回放 ===")
    if fname:
        A("样本: %s" % fname)
    A("")
    A("-- 解析 --")
    A("总行数        %8d" % st["lines"])
    A("访问日志行    %8d   %5.1f%%  解析成功 %d"
      % (st["parsed"], pct(st["parsed"], st["lines"]), st["parsed"]))
    A("业务日志行    %8d   %5.1f%%  已跳过"
      % (st["lines"] - st["parsed"], pct(st["lines"] - st["parsed"], st["lines"])))
    A("  ├ 播放进度  %8d  (含剧名/季集, 可补内容维度)" % st["biz_play"])
    A("  ├ 错误堆栈  %8d  (图片/条目服务失败, 负载信号)" % st["biz_err"])
    A("  └ 其他      %8d  (搜索词/启动日志等)" % st["biz_other"])
    A("")
    A("  请求行      %8d" % st["req"])
    A("  响应行      %8d" % st["resp"])
    A("配对成功      %8d   %5.1f%% (占请求行)" % (st["paired"], pct(st["paired"], st["req"])))
    A("孤儿请求      %8d   (无响应: 超时/断连)" % st["orphan_req"])
    A("孤儿响应      %8d   (Emby 未记该请求的请求行)" % st["orphan_resp"])
    if st.get("orphan_resp"):
        orf = st["orphan_resp"]
        A("  ├ URL 带 uid  %8d  %5.1f%%" % (st.get("orfix_uid", 0),
                                            pct(st.get("orfix_uid", 0), orf)))
        A("  ├ 播放器补全  %8d  %5.1f%%" % (st.get("orfix_ua", 0),
                                            pct(st.get("orfix_ua", 0), orf)))
        A("  └ 仍无 UA     %8d  %5.1f%%" % (st.get("orfix_none", 0),
                                            pct(st.get("orfix_none", 0), orf)))
    A("")
    A("-- 归因命中(请求级, 共 %d 条) --" % s["records"])
    A("UserId 直取   %8d   %5.1f%%" % (s["uid"], pct(s["uid"], n)))
    A("DeviceId      %8d   %5.1f%%" % (s["did"], pct(s["did"], n)))
    A("仅 IP 可兜底  %8d   %5.1f%%  ← 待会话映射补全" % (s["ip"], pct(s["ip"], n)))
    A("无法归因      %8d   %5.1f%%" % (s["none"], pct(s["none"], n)))
    A("独立 actor 数  %6d" % s["actors"])
    A("")
    A("-- uid 来源 --")
    for k, v in s["uid_src"].most_common():
        A("  %-10s %8d" % ({"query": "查询参数", "path": "路径段", "hdr": "请求头",
                           "auth": "授权头", "bare": "裸参数", "无": "未取到"}.get(k, k), v))
    A("")
    A("-- 播放器名来源 --")
    for k, v in s["ua_src"].most_common():
        A("  %-12s %8d" % (k or "无", v))
    A("")
    A("-- 请求分类 --")
    for k, v in s["cls"].most_common():
        A("  %-8s %8d   %5.1f%%" % (k, v, pct(v, n)))
    A("")
    A("-- 播放器 Top 10 --")
    for k, v in s["names"].most_common(10):
        A("  %-28s %8d   %5.1f%%" % (k, v, pct(v, n)))
    A("")
    A("-- 负载相关 --")
    A("慢请求(>=3s)  %8d   %5.1f%%" % (s["slow"], pct(s["slow"], n)))
    A("5xx 错误      %8d" % s["errs"])
    if s["minutes"]:
        vals = sorted(s["minutes"].values())
        A("覆盖分钟数    %8d" % len(s["minutes"]))
        A("每分钟请求     平均 %.1f / 峰值 %d" % (sum(vals) / len(vals), vals[-1]))
    return "\n".join(L)
