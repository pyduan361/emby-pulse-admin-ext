#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Emby 访问日志采集器 v2 —— 解析 + 归因聚合 + 上报。

与 v1 的差别：
  v1 只按 (分钟, UA, 请求类型) 计数，无法回答「是谁」。
  v2 按 (分钟, actor, 请求类型) 聚合，并剥离系统自身与扫描流量，
     同时累计耗时，用于把负载尖峰归因到具体的人。

用法：
  python _req_collector_v2.py --replay _emby_sample.txt        # 离线回放
  python _req_collector_v2.py --replay FILE --json out.json    # 顺带导出上报包
  python _req_collector_v2.py                                  # 线上采集(systemd)
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections import Counter

from _req_parse import iter_records, parse_line, clean
import _session_snap as SS

CONFIG = "/opt/ep-ext-new/config/config.json"
PANEL = "http://127.0.0.1:10309/api/reqfreq/ingest"
PANEL_SNAP = "http://127.0.0.1:10309/api/reqfreq/session"
SSH_HOST = os.getenv("EMBY_SSH_HOST", "root@103.236.99.177")
SSH_PORT = os.getenv("EMBY_SSH_PORT", "55510")
# 密码不进仓库：systemd 通过 EnvironmentFile=/opt/req-collector/collector.env
# 注入 EMBY_SSH_PASS；也允许直接 export 后手工跑。
SSH_PASS = os.getenv("EMBY_SSH_PASS", "")
LOG = "/data/emby-config/logs/embyserver.txt"
STATE = "/opt/req-collector/state.json"
HTTP_STATE = "/opt/req-collector/http_state.json"
BACKFILL = 30000
FLUSH_SEC = 10
SNAP_SEC = 60
DEV_SEC = 300            # /Devices 2148 台，变化慢；5 分钟刷一次，落库靠 upsert
NODE_SEC = 60            # 主机负载采样间隔
RESUME_GAP = 1800
SLOW_MS = 3000

# 服务器的对外端口(:9532)经反代后，源 IP 会被改写成服务器自己，真实 IP 丢失。
# 这类请求的 UA 仍是真实播放器，属于用户流量，不能算系统自身——只能标记
# 「IP 不可用」。早期版本把 IP 等于本机直接判成 s:local，等于把一成多的
# 真实用户划给了系统，已纠正。
LOCAL_IPS = {x.strip() for x in os.environ.get(
    "REQ_LOCAL_IPS", "103.236.99.177").split(",") if x.strip()}

# 回环 + 内网地址：请求根本没上网，来自宿主机上的脚本/探活（实测是带 api_key
# 轮询 ScheduledTasks / Sessions），或经 docker 网关(192.168.0.1)转进来的本机调用。
# 这类既不是用户，也不是「反代改写」——反代改写出来的是宿主机公网地址
# (103.236.99.177)，而且 nginx 会补 X-Real-IP，真实 IP 早就被优先取走了。
# 不剥离的话会凭空多出一个「100% 5xx 的用户」（Emby 重启时探活全 503）。
LOOPBACK = {"127.0.0.1", "::1", "0:0:0:0:0:0:0:1", "localhost"}


def is_local_ip(ip):
    if not ip:
        return False
    if ip in LOOPBACK:
        return True
    if ip.startswith(("127.", "10.", "192.168.", "169.254.")):
        return True
    m = re.match(r"172\.(\d+)\.", ip)
    return bool(m and 16 <= int(m.group(1)) <= 31)

# 异常明细落库阈值：与 req_min 的慢请求口径(SLOW_MS)一致，5xx 则不论快慢全留。
EVT_MS = 3000
EVT_MAX = 400            # 单批上限，防止极端故障把上报包撑爆
EVT_SECRET = re.compile(r"(api_key|api_?token|X-Emby-Token|access_token)=([^&,\s]+)", re.I)

# 上游依赖统计要排掉「自己人」：采集器所在机（面板 API）、Emby 自身、回环。
# 这些慢是自家链路慢，跟内容源质量无关，混进去会掩盖真问题。
# 注意不能把 em.mlhyy.top 排掉——它既是 Emby 的入口也是内容源代理，
# 内容是靠 :9001 端口区分的，排掉就看不见 strm 卡死了。
LOCAL_HOSTS = {x.strip() for x in os.environ.get(
    "REQ_LOCAL_HOSTS", "186.244.203.29").split(",") if x.strip()}
LOCAL_HOSTS |= LOCAL_IPS | {"127.0.0.1", "localhost", "192.168.0.1"}


def is_self_host(host):
    """netloc 带端口，判自己要按去掉端口后的主机比。"""
    if not host:
        return True
    return host in LOCAL_HOSTS or host.rsplit(":", 1)[0] in LOCAL_HOSTS

# 脚本类 UA：不是播放器，单独记为 bot，避免算到「用户」头上。
BOT_UAS = {"python-requests", "python-urllib", "go-http-client",
           "curl", "wget", "scrapy", "okhttp", "java", "axios"}


def ip_fp(ip, name, ver=""):
    """IP 指纹：不落原始 IP，只留可关联的短哈希。

    走 :9532 的请求被反代改写成本机 IP，且日志里不带 X-Forwarded-For，
    真实地址不可得。这类改用「播放器+版本」当指纹，并以 L 开头标记
    「IP 不可信」，查询时 actor LIKE 'i:L%' 可单独筛出。
    """
    if ip in LOCAL_IPS:
        h = hashlib.sha1(("local|%s|%s" % (name or "?", ver or "")).encode()).hexdigest()[:11]
        return "L" + h
    return hashlib.sha1(("%s|%s" % (ip, name or "?")).encode()).hexdigest()[:12]


def actor_of(r):
    """归因降级链：面板/脚本 → UserId → 设备 → IP → 反代直连 → 未知。

    系统源放在最前，是因为面板脚本会带 admin 的 UserId，
    若先判 uid 就会把面板查库流量算成「管理员本人在用」。
    面板查询按路径判定而非 IP，换机器/换出口都不会失效。
    """
    if r["cls"] == "面板查询":
        return "s:panel"
    if is_local_ip(r["ip"]):
        return "s:local"
    if (r["name"] or "").lower() in BOT_UAS and not r["uid"]:
        return "s:bot"
    if r["uid"]:
        return "u:" + r["uid"]
    if r["did"]:
        return "d:" + r["did"]
    if r["ip"]:
        return "i:" + ip_fp(r["ip"], r["name"], r["ver"])
    return "x:none"


def sanitize(path):
    """日志里的 URL 带着 api_key=X-Emby-Token 明文，落库前必须打码。

    Emby 会把完整请求行写进日志，包括 api_key 参数；采集器一旦把它存进库，
    面板页面、导出、日志备份都会成为密钥泄露面。只保留键名，值替换成 ***。
    """
    p = (path or "").strip()
    p = EVT_SECRET.sub(lambda m: m.group(1) + "=***", p)
    return p[:300]


class Agg:
    """按 (分钟, actor, 请求类型) 聚合，字段直接对齐 req_min 表。

    map 不为空时，会先用会话快照把 IP 指纹提升为真实用户；
    提升来源记在 how 里，便于核对「这条归因到底是猜的还是查到的」。
    """

    def __init__(self, smap=None):
        self.rows = {}
        self.evts = []       # 慢请求 / 5xx 明细，只留异常，量很小（约 1% 请求）
        self.up = {}         # (分钟, host, kind) -> 上游依赖失败计数
        self.ua_of = {}      # actor -> (播放器名, 版本)，用于回填无 UA 的记录
        # 孤儿响应行（约 27%）没有 UA，但同一台设备/同一个出口的相邻请求
        # 一定有。按 IP 和 DeviceId 各留一份带时间戳的缓存，用来补全。
        self.ua_ip = {}      # ip -> (名, 版本, epoch)
        self.ua_did = {}     # did -> (名, 版本, epoch)
        self.n = 0
        self.map = smap
        self.how = Counter()
        self._ep = {}

    def _epoch(self, ts):
        """'2026-12-11 21:35:05.953' -> epoch，按分钟缓存避免逐行 strptime。"""
        m = ts[:16]
        v = self._ep.get(m)
        if v is None:
            try:
                v = time.mktime(time.strptime(m, "%Y-%m-%d %H:%M"))
            except Exception:
                v = 0
            self._ep[m] = v
        return v

    def add(self, r):
        minute = r["ts"][:16]
        base = actor_of(r)
        if self.map is not None:
            act, how = self.map.resolve(base, r["name"], r["iid"], r["ip"],
                                        r["did"], ts=self._epoch(r["ts"]))
        else:
            act, how = base, "given"
        self.how[how] += 1

        raw = r["name"] or ""
        name = raw if raw and raw != "未知" else ""
        ver = r["ver"] or ""
        if name:
            # 自己带着 UA 的请求是最好的样本，立刻进缓存给后续孤儿行用。
            now = self._epoch(r["ts"])
            if r["ip"]:
                self.ua_ip[r["ip"]] = (name, ver, now)
            if r["did"]:
                self.ua_did[str(r["did"])] = (name, ver, now)
        elif r["did"] and str(r["did"]) in self.ua_did:
            name, ver = self.ua_did[str(r["did"])][:2]
        elif r["ip"] and r["ip"] in self.ua_ip:
            name, ver = self.ua_ip[r["ip"]][:2]
        elif self.ua_of.get(act):
            name, ver = self.ua_of[act]

        # 账号名与设备历史播放器：不是改 actor 身份，只补「显示用的标签」。
        # 一个 NAT 出口可能对应多人，所以这里的归属只作展示，绝不合并计数。
        uname, isrc, app, av = "", "", "", ""
        if self.map is not None:
            uname, app, av, isrc = self.map.who(act, r["did"], r["ip"])
        if not name and app:
            name, ver = app, av
        if name:
            self.ua_of[act] = (name, ver)

        key = (minute, act, r["cls"])
        # uid 是账号的唯一键，un 只是显示名。没解析到 uid 时用 actor 的
        # u: 前缀反推——actor_of() 只有拿到 uid 才会产出 u:。
        uid = r.get("uid") or (act[2:] if act.startswith("u:") else "")
        d = self.rows.get(key)
        if not d:
            d = {"m": minute, "act": act, "ua": name or "未知", "ver": ver,
                 "un": uname, "isrc": isrc, "uid": uid,
                 "cls": r["cls"],
                 "c": 0, "ms": 0, "mx": 0, "slow": 0, "err": 0}
            self.rows[key] = d
        else:
            if d["ua"] == "未知" and name:
                d["ua"], d["ver"] = name, ver
            if not d["un"] and uname:
                d["un"], d["isrc"] = uname, isrc
            if not d["uid"] and uid:
                d["uid"] = uid
        d["c"] += 1
        d["ms"] += r["ms"]
        if r["ms"] > d["mx"]:
            d["mx"] = r["ms"]
        if r["ms"] >= SLOW_MS:
            d["slow"] += 1
        if r["code"] >= 500:
            d["err"] += 1
        self.n += 1

        # 明细只在「出错」或「明显慢」时留：聚合表回答不了「哪条内容、多少秒」，
        # 而全量明细既没必要也存不起。阈值同 SLOW_MS，5xx 不论快慢都要。
        if (r["code"] >= 500 or r["ms"] >= EVT_MS) and len(self.evts) < EVT_MAX:
            self.evts.append({
                "ts": r["ts"][:19], "act": act, "ua": name or "未知", "ver": ver,
                "un": uname, "isrc": isrc, "uid": uid,
                "cls": r["cls"], "path": sanitize(r["path"]),
                "iid": (r["iid"] or "")[:40], "ms": int(r["ms"]),
                "code": int(r["code"])})

    def payload(self):
        return list(self.rows.values())

    def flush(self):
        """结算一批，顺手把仍为未知的 UA 用该 actor 的已知值回填。"""
        for d in self.rows.values():
            if d["ua"] == "未知" and d["act"] in self.ua_of:
                d["ua"], d["ver"] = self.ua_of[d["act"]]
        rows = list(self.rows.values())
        self.rows.clear()
        return rows

    def take_evt(self):
        """取走本轮异常明细；上报失败时调用方需自行放回。"""
        e = self.evts
        self.evts = []
        return e

    def add_up(self, minute, host, kind, ms):
        """上游依赖事件按 (分钟, host, kind) 收敛。

        同一分钟内同一 host 反复超时，对排查来说只关心「几次」，
        不关心每一次的秒数——所以只计数、累加耗时。
        """
        if not host or is_self_host(host):
            return
        k = (minute, host, kind)
        d = self.up.get(k)
        if not d:
            d = {"m": minute, "host": host, "kind": kind, "c": 0, "ms": 0}
            self.up[k] = d
        d["c"] += 1
        d["ms"] += ms or 0

    def take_up(self):
        u = list(self.up.values())
        self.up.clear()
        return u


def report_agg(p, st, n_req, how=None):
    by_act = Counter()
    by_sys = Counter()
    per_min = Counter()
    by_cls = Counter()
    for d in p:
        by_act[d["act"]] += d["c"]
        per_min[d["m"]] += d["c"]
        by_cls[d["cls"]] += d["c"]
    for a, c in by_act.items():
        by_sys[a.split(":")[0]] += c

    total = sum(by_sys.values()) or 1
    L = []
    A = L.append
    A("=== 采集器 v2 离线回放 ===")
    A("访问日志行 %d / 解析 %d / 配对 %d (%.1f%%)"
      % (st.get("lines", 0), st.get("parsed", 0), st.get("paired", 0),
         st.get("paired", 0) * 100.0 / max(1, st.get("req", 1))))
    A("业务日志行 %d (播放进度 %d / 错误 %d)"
      % (st.get("biz_play", 0) + st.get("biz_err", 0) + st.get("biz_other", 0),
         st.get("biz_play", 0), st.get("biz_err", 0)))
    A("")
    A("请求 %d 条 → 聚合 %d 行 (压缩比 %.1fx)"
      % (n_req, len(p), n_req / max(1, len(p))))
    if per_min:
        pm, pv = per_min.most_common(1)[0]
        A("覆盖 %d 分钟 · 平均 %.1f 次/分 · 峰值 %d 次/分 (%s)"
          % (len(per_min), total / len(per_min), pv, pm[11:]))
    A("")
    A("-- 流量归属 --")
    names = {"s": "系统自身(面板/脚本)", "u": "UserId 直取",
             "d": "设备 ID", "i": "IP 指纹", "x": "无法归因"}
    for k in ["s", "u", "d", "i", "x"]:
        if by_sys.get(k):
            A("  %-20s %6d  %5.1f%%" % (names[k], by_sys[k],
                                         by_sys[k] * 100.0 / total))
    user_req = total - by_sys.get("s", 0)
    A("")
    A("剥离系统流量后：用户请求 %d 次 (%.1f%%)" % (user_req, user_req * 100.0 / total))
    if per_min:
        A("  折合 %.1f 次/分" % (user_req / len(per_min)))
    # 归因质量：uid 覆盖率决定「能不能查到人」，孤儿响应的补全率决定
    # 嫌疑榜里还有多少行只有 IP。这两个数下降就说明埋点回退了。
    uid_req = by_sys.get("u", 0)
    A("")
    A("-- 归因质量 --")
    A("  uid 命中      %6d  %5.1f%% (用户流量内 %.1f%%)"
      % (uid_req, uid_req * 100.0 / total, uid_req * 100.0 / max(1, user_req)))
    if st.get("orphan_resp"):
        orf = st["orphan_resp"]
        A("  孤儿响应      %6d  · 带 uid %d (%.1f%%) · 补播放器 %d (%.1f%%) · 仍缺 UA %d"
          % (orf, st.get("orfix_uid", 0), st.get("orfix_uid", 0) * 100.0 / orf,
             st.get("orfix_ua", 0), st.get("orfix_ua", 0) * 100.0 / orf,
             st.get("orfix_none", 0)))
    if how and set(how) != {"given"}:
        A("")
        A("-- 会话/设备映射（把 IP 指纹提升为人）--")
        hn = {"given": "原有归属(u:/s:)", "device": "设备 ID 在线会话",
              "dev_hist": "设备历史(/Devices)", "item": "条目匹配",
              "ip": "真实 IP", "client": "播放器名", "learn": "同 actor 学习",
              "amb": "同名多人(拒绝猜)", "none": "会话里没有", "skew": "快照不同期(不猜)"}
        for k, v in how.most_common():
            A("  %-18s %6d  %5.1f%%" % (hn.get(k, k), v, v * 100.0 / total))
    A("")
    A("-- 请求类型 --")
    for k, v in by_cls.most_common():
        A("  %-8s %6d  %5.1f%%" % (k, v, v * 100.0 / total))
    A("")
    A("-- 请求量 Top 8 的 actor --")
    for a, c in by_act.most_common(8):
        A("  %-22s %6d  %5.1f%%" % (a, c, c * 100.0 / total))
    slow = sum(d["slow"] for d in p)
    err = sum(d["err"] for d in p)
    A("")
    A("慢请求(>=3s) %d · 5xx %d" % (slow, err))
    A("")
    A("-- 聚合行样例 --")
    for d in p[:3]:
        A("  " + json.dumps(d, ensure_ascii=False))
    return "\n".join(L)


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            m = (json.load(f) or {}).get("minute") or ""
        if not m:
            return ""
        last = time.mktime(time.strptime(m, "%Y-%m-%d %H:%M"))
        return m if (time.time() - last) < RESUME_GAP else ""
    except Exception:
        return ""


def save_state(minute):
    if not minute:
        return
    try:
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump({"minute": minute, "at": int(time.time())}, f)
    except Exception:
        pass


def token():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return (json.load(f) or {}).get("req_ingest_token") or ""
    except Exception:
        return ""


def post(tok, rows, node=None, evts=None, up=None):
    body = {"rows": rows}
    if node:
        body["node"] = node
    if evts:
        body["evt"] = evts
    if up:
        body["up"] = up
    data = json.dumps(body, ensure_ascii=False).encode()
    req = urllib.request.Request(PANEL, data=data, headers={
        "Content-Type": "application/json", "X-Ingest-Token": tok})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode() or "{}")


def node_probe(prev):
    """读 Emby 宿主机的负载（采集器跑在跳板机上，只能 SSH 过去读 /proc）。

    CPU 用两次采样的累计值差分，间隔就是 NODE_SEC；60 秒的窗口对判断
    「这一分钟是不是被压住了」足够细。iowait 单列，因为库扫描造成的
    卡顿往往是 iowait 先起来，而不是 cpu 打满。
    """
    cmd = ["sshpass", "-p", SSH_PASS, "ssh",
           "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8",
           "-p", SSH_PORT, SSH_HOST,
           "cat /proc/loadavg; echo @@; head -1 /proc/stat; echo @@; "
           "grep -E 'MemTotal:|MemAvailable:' /proc/meminfo; echo @@; "
           "cat /proc/net/dev; echo @@; grep -c '^cpu[0-9]' /proc/stat"]
    out = subprocess.run(cmd, capture_output=True, text=True,
                         timeout=25).stdout or ""
    parts = [p.strip() for p in out.split("@@")]
    if len(parts) < 4:
        raise RuntimeError("返回值不完整")

    la = parts[0].split()
    load1 = float(la[0]) if la else 0.0

    st = parts[1].split()
    v = [int(x) for x in st[1:9]] if len(st) >= 10 else []
    if len(v) < 5:
        raise RuntimeError("stat 解析失败")
    cpu_total = sum(v)
    idle, iowait = v[3], v[4]
    ncpu = int(parts[4]) if len(parts) > 4 and parts[4].isdigit() else 0

    mem_total = mem_avail = 0
    for line in parts[2].splitlines():
        f = line.split()
        if len(f) >= 2 and f[0] == "MemTotal:":
            mem_total = float(f[1])
        elif len(f) >= 2 and f[0] == "MemAvailable:":
            mem_avail = float(f[1])

    rx = tx = 0.0
    for line in parts[3].splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        if name == "lo" or not name:
            continue
        f = rest.split()
        if len(f) >= 9:
            rx += float(f[0])
            tx += float(f[8])

    now = time.time()
    cpu_pct = iowait_pct = 0.0
    rx_rate = tx_rate = 0.0
    if prev:
        dtotal = cpu_total - prev["total"]
        dt = now - prev["ts"]
        if dtotal > 0 and dt > 1:
            cpu_pct = max(0.0, min(100.0, (dtotal - (idle - prev["idle"]))
                                  * 100.0 / dtotal))
            iowait_pct = max(0.0, min(100.0, (iowait - prev["iowait"])
                                     * 100.0 / dtotal))
        if dt > 1:
            rx_rate = max(0.0, (rx - prev["rx"]) / dt / 1048576.0)
            tx_rate = max(0.0, (tx - prev["tx"]) / dt / 1048576.0)

    new_prev = {"total": cpu_total, "idle": idle, "iowait": iowait,
                "rx": rx, "tx": tx, "ts": now}
    row = {
        "m": time.strftime("%Y-%m-%d %H:%M"),
        "load1": round(load1, 2), "cpu": round(cpu_pct, 1),
        "iowait": round(iowait_pct, 1),
        "mem": round((mem_total - mem_avail) * 100.0 / mem_total, 1)
        if mem_total else 0.0,
        "rx": round(rx_rate, 3), "tx": round(tx_rate, 3), "ncpu": ncpu,
    }
    return row, new_prev


def node_loop(tok, stop):
    """每 NODE_SEC 采一次主机负载并上报。失败静默重试，不影响日志采集。"""
    prev = None
    while not (stop is not None and stop.is_set()):
        try:
            row, prev = node_probe(prev)
            if tok:
                try:
                    post(tok, [], row)
                except Exception as e:
                    print("负载上报失败 %s" % e, flush=True)
            else:
                print("负载 load=%.2f cpu=%.1f%% iowait=%.1f%% mem=%.1f%% "
                      "net=%.2f/%.2f MB/s"
                      % (row["load1"], row["cpu"], row["iowait"], row["mem"],
                         row["rx"], row["tx"]), flush=True)
        except Exception as e:
            print("负载采集失败 %s: %s" % (type(e).__name__, e), flush=True)
        if stop is not None:
            stop.wait(NODE_SEC)
        else:
            time.sleep(NODE_SEC)


def post_snap(tok, rows, devs=None):
    body = json.dumps({"rows": rows, "devs": devs or []}, ensure_ascii=False).encode()
    req = urllib.request.Request(PANEL_SNAP, data=body, headers={
        "Content-Type": "application/json", "X-Ingest-Token": tok})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode() or "{}")


def snap_loop(smap, tok, once=False, stop=None):
    """每 SNAP_SEC 秒刷新会话映射并上报；/Devices 每 DEV_SEC 秒刷一次。

    两台 Emby（常规 + 追新）会话都采，每行带台号 srv，供面板按账号合并统计
    共享号；日志归因索引（smap）只吃常规台会话，避免追新台同名播放器/条目
    把常规台日志认错人。某一台拉取失败只跳过该台，另一台照常上报。
    失败时保留上一轮的映射不清空：Emby 偶尔超时，宁可让索引多活一分钟，
    也不要把这 60 秒的请求全部退化成 IP 指纹。
    """
    dev_n = 0
    dev_next = 0
    while True:
        pending = []
        try:
            cfgs = SS.load_cfgs()
            if not cfgs:
                raise RuntimeError("没有配置完整的 Emby 实例")
            now = time.time()
            pub = []
            rows_main = None
            srv_note = []
            for srv, host, key in cfgs:
                try:
                    sessions = SS.fetch(server=(srv, host, key))
                    rows = SS.build(sessions, now, srv=srv)
                    if srv == "1":
                        rows_main = rows
                    pub.extend(SS.public(rows))
                    srv_note.append("台%s:%d" % (srv, len(rows)))
                except Exception as e:
                    print("实例 %s 会话拉取失败 %s: %s"
                          % (srv, type(e).__name__, e), flush=True)
            if not srv_note:
                raise RuntimeError("两台 Emby 会话拉取均失败")
            if rows_main is not None:
                smap.load(rows_main, now)

            if now >= dev_next:
                try:
                    devs = SS.build_dev(SS.fetch_devices())
                    if rows_main is not None:
                        smap.load_devices(devs, now)
                    dev_n, dev_next = len(devs), now + DEV_SEC
                    pending = devs          # 设备表随本次会话一起上报，省一次往返
                except Exception as e:
                    print("设备历史失败 %s: %s" % (type(e).__name__, e), flush=True)

            if tok:
                try:
                    post_snap(tok, pub, pending)
                except Exception as e:
                    print("快照上报失败 %s" % e, flush=True)
            print("会话 %d 条(播放中 %d, %s) · 索引 ip=%d client=%d item=%d did=%d 设备历史=%d"
                  % (len(pub), sum(1 for r in pub if r["iid"]), ",".join(srv_note),
                     len(smap.by_ip), len(smap.by_client), len(smap.by_item),
                     len(smap.by_did), dev_n), flush=True)
        except Exception as e:
            print("会话快照失败 %s: %s" % (type(e).__name__, e), flush=True)
        if once or (stop is not None and stop.is_set()):
            return
        time.sleep(SNAP_SEC)


def http_mode() -> bool:
    """拿不到 Emby 宿主机 SSH 密码（或显式 --http）时走 HTTP 日志接口。

    原理：Emby 的 /System/Logs 列出日志文件大小与修改时间（很小），
    发现 embyserver.txt 有变化才下载全文（gzip 后约 1MB），按上次读到的
    行数只产出新增部分；日志轮转 / 截断时回退到尾部重读。
    这样不用 SSH、不用 sshpass，只需要面板配置里已有的 Emby API Key。
    """
    return ("--http" in sys.argv) or (not SSH_PASS)


def _cfg():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


class HttpLogTail:
    """用 Emby HTTP API 增量读取访问日志，接口对齐 Popen(stdout=...)。"""

    POLL = 15
    MAX_WINDOW = 6000          # 轮转后最多回读的尾部行数

    def __init__(self, backfill=0):
        self.backfill = int(backfill or 0)
        self.n = 0
        self.sig = ""
        self.size = None
        self.mtime = ""
        st = {}
        try:
            with open(HTTP_STATE, encoding="utf-8") as f:
                st = json.load(f) or {}
        except Exception:
            st = {}
        try:
            self.n = int(st.get("lines") or 0)
        except Exception:
            self.n = 0
        self.sig = str(st.get("sig") or "")
        self.size = st.get("size")
        self.mtime = str(st.get("mtime") or "")

    def _save(self):
        try:
            with open(HTTP_STATE, "w", encoding="utf-8") as f:
                json.dump({"lines": self.n, "sig": self.sig,
                           "size": self.size, "mtime": self.mtime}, f)
        except Exception:
            pass

    @staticmethod
    def _open(url, key, timeout):
        import gzip as _gz
        req = urllib.request.Request(url, headers={
            "X-Emby-Token": key, "Accept-Encoding": "gzip",
            "Accept": "*/*", "User-Agent": "python-urllib"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                raw = _gz.decompress(raw)
            return raw.decode("utf-8", "ignore")

    def _info(self, host, key):
        txt = self._open(host + "/System/Logs", key, 20)
        for it in json.loads(txt or "[]"):
            if str((it or {}).get("Name") or "") == "embyserver.txt":
                return it
        return {}

    def _download(self, host, key):
        txt = self._open(host + "/System/Logs/Log?name=embyserver.txt", key, 180)
        return txt.splitlines()

    @staticmethod
    def _sig(line):
        return hashlib.sha1((line or "").encode("utf-8", "ignore")).hexdigest()[:12]

    def lines(self):
        warned = False
        while True:
            try:
                c = _cfg()
                host = str(c.get("emby_host") or "").rstrip("/")
                key = str(c.get("emby_api_key") or "")
                if not (host and key):
                    if not warned:
                        print("[采集器HTTP] 缺少 emby_host / emby_api_key", flush=True)
                        warned = True
                    time.sleep(15)
                    continue
                info = self._info(host, key)
                size = int((info or {}).get("Size") or 0)
                mtime = str((info or {}).get("DateModified") or "")
                changed = (info and (size != self.size or mtime != self.mtime))
                first = bool(info) and not self.sig and self.size is None
                if changed or first:
                    body = self._download(host, key)
                    total = len(body)
                    if first:
                        skip = self.backfill if self.backfill > 0 else 0
                        self.n = max(0, total - skip) if skip else total
                    elif self.n > total or (
                            self.n >= 1 and total >= self.n and
                            self._sig(body[self.n - 1]) != self.sig):
                        # 日志被轮转 / 截断：行号对不上，回退重读尾部，交给上层按分钟去重
                        self.n = max(0, total - self.MAX_WINDOW)
                    fresh = body[self.n:]
                    # 先记断点再产出：进程中途重启不会把同一分钟重复计数，
                    # 与上层 state.json 的 last_minute 去重口径一致。
                    self.n = total
                    self.sig = self._sig(body[-1]) if body else ""
                    self.size = size
                    self.mtime = mtime
                    self._save()
                    for ln in fresh:
                        yield ln
                time.sleep(self.POLL)
            except Exception as e:
                print("[采集器HTTP] 拉取日志失败 %s: %s" % (type(e).__name__, e), flush=True)
                time.sleep(15)

    def kill(self):
        return

    @property
    def stdout(self):
        return self.lines()


def stream(backfill):
    if http_mode():
        return HttpLogTail(backfill)
    cmd = ["sshpass", "-p", SSH_PASS, "ssh",
           "-o", "StrictHostKeyChecking=no",
           "-o", "ServerAliveInterval=15",
           "-o", "ServerAliveCountMax=3",
           "-p", SSH_PORT, SSH_HOST,
           "tail -F -n %d %s" % (backfill, LOG)]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=1, text=True, errors="ignore")


def drain_up(agg, buf, floor=""):
    """把解析器顺手收集的上游事件并入聚合器。

    上游事件和访问记录走两条路：前者不参与配对，所以不能在 add() 里处理；
    断点重放时要按分钟丢弃，否则重启会把同一批故障重复计数。
    """
    if not buf:
        return
    for m, host, kind, ms in buf:
        if floor and m < floor:
            continue
        agg.add_up(m, host, kind, ms)
    del buf[:]


def run_live():
    tok = token()
    if not tok:
        print("没有 req_ingest_token，退出", flush=True)
        return
    last_minute = load_state()
    smap = SS.SessionMap()
    agg = Agg(smap)
    stop = threading.Event()
    threading.Thread(target=snap_loop, args=(smap, tok),
                     kwargs={"stop": stop}, daemon=True).start()
    if not http_mode():
        # 主机负载（/proc）只能 SSH 读；HTTP 模式拿不到就跳过，不影响请求频率采集
        threading.Thread(target=node_loop, args=(tok, stop), daemon=True).start()
    upbuf = []
    while True:
        proc = stream(0 if last_minute else BACKFILL)
        last = time.time()
        try:
            for rec in iter_records(proc.stdout, None, upbuf):
                m = rec["ts"][:16]
                if last_minute and m < last_minute:
                    continue          # 断点之前的不再计，避免重复累加
                if m > last_minute:
                    last_minute = m
                    save_state(m)
                agg.add(rec)
                if time.time() - last < FLUSH_SEC:
                    continue
                rows = agg.flush()
                evts = agg.take_evt()
                drain_up(agg, upbuf, last_minute)
                up = agg.take_up()
                last = time.time()
                try:
                    post(tok, rows, evts=evts, up=up)
                except Exception as e:
                    print("上报失败 %s" % e, flush=True)
                    # 失败的行放回缓冲区时要「合并」而不是覆盖：这批行可能在
                    # 失败后又累积了同键的新计数，直接赋值会把新增的丢掉。
                    for r in rows:
                        k = (r["m"], r["act"], r["cls"])
                        cur = agg.rows.get(k)
                        if not cur:
                            agg.rows[k] = r
                            continue
                        cur["c"] += r["c"]
                        cur["ms"] += r["ms"]
                        cur["mx"] = max(cur["mx"], r["mx"])
                        cur["slow"] += r["slow"]
                        cur["err"] += r["err"]
                        if cur["ua"] == "未知" and r["ua"] != "未知":
                            cur["ua"], cur["ver"] = r["ua"], r["ver"]
                    if evts:
                        agg.evts = (evts + agg.evts)[:EVT_MAX]
                    for u in up:      # 上游事件同理回灌，下轮重发
                        agg.add_up(u["m"], u["host"], u["kind"], u["ms"])
        except Exception as e:
            print("读取中断 %s" % e, flush=True)
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            rows = agg.flush()
            evts = agg.take_evt()
            drain_up(agg, upbuf, last_minute)
            up = agg.take_up()
            if rows or evts or up:
                try:
                    post(tok, rows, evts=evts, up=up)
                except Exception:
                    pass
        time.sleep(3)


def run_dry(minutes=10, backfill=0):
    """连上日志 tail -F，跑 N 分钟，只打印不上报。

    backfill>0 时先回吐最近 N 行，用于在低流量时段拿到有统计意义的样本。
    注意：这里刻意不调用 flush()，否则每 10 秒清空一次，最终报告只剩最后一批
    （曾因此把「111 次请求」报成「4 行 / 覆盖 1 分钟」）。
    """
    import signal

    seconds = int(float(minutes) * 60)
    st = {}
    smap = SS.SessionMap()
    agg = Agg(smap)
    stop = threading.Event()
    threading.Thread(target=snap_loop, args=(smap, None),
                     kwargs={"stop": stop}, daemon=True).start()
    threading.Thread(target=node_loop, args=(None, stop), daemon=True).start()
    t0 = time.time()
    last = t0
    proc = stream(backfill)

    def _stop(_sig, _frm):
        raise KeyboardInterrupt

    signal.signal(signal.SIGALRM, _stop)
    signal.alarm(seconds)
    print("dry-run 开始 · 观测 %g 分钟 · 回溯 %d 行 · 不上报"
          % (minutes, backfill), flush=True)

    try:
        for rec in iter_records(proc.stdout, st):
            agg.add(rec)
            now = time.time()
            if now - last >= FLUSH_SEC:
                rows = agg.payload()
                el = int(now - t0)
                top = Counter(r["act"] for r in rows).most_common(2)
                print("[%02d:%02d] 累计 %d 次 · %.0f 次/分 · %d 行 · %s"
                      % (el // 60, el % 60, agg.n,
                         agg.n / max(1.0, el / 60.0), len(rows),
                         ", ".join("%s×%d" % (a, c) for a, c in top) or "-"),
                      flush=True)
                last = now
    except KeyboardInterrupt:
        pass
    except Exception as e:
        print("采集中断 %s: %s" % (type(e).__name__, e), flush=True)
    finally:
        signal.alarm(0)
        stop.set()
        try:
            proc.kill()
        except Exception:
            pass

    rows = agg.payload()
    el = (time.time() - t0) / 60.0
    print("\n" + "=" * 52)
    print("dry-run 结束 · 实观测 %.1f 分钟" % el)
    print(report_agg(rows, st, agg.n, agg.how))


def run_replay(path, json_out=None, snap=None):
    st = {}
    smap = None
    if snap:
        with open(snap, encoding="utf-8") as f:
            d = json.load(f) or {}
        smap = SS.SessionMap().load(d.get("rows") or [], d.get("at"))
        devs = d.get("devs") or []
        if devs:
            smap.load_devices(devs, d.get("at"))
        print("已载入快照 %s · 会话 %d 行 · 设备 %d 台 · 时间差保护 ±%ds\n"
              % (snap, len(d.get("rows") or []), len(devs), SS.SKEW_SEC))
    agg = Agg(smap)
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for rec in iter_records(f, st):
            agg.add(rec)
    rows = agg.flush()
    print(report_agg(rows, st, agg.n, agg.how))
    if json_out:
        with open(json_out, "w", encoding="utf-8") as f:
            json.dump({"rows": rows}, f, ensure_ascii=False)
        print("\n上报包已写入 %s (%d 行)" % (json_out, len(rows)))


def main():
    # --replay 是纯离线路径：不需要 SSH，也不该被密码检查挡住，
    # 否则改完解析器想在本地验证覆盖率都跑不起来。
    if "--replay" in sys.argv:
        i = sys.argv.index("--replay")
        path = sys.argv[i + 1] if i + 1 < len(sys.argv) else "_emby_sample.txt"
        out = None
        if "--json" in sys.argv:
            j = sys.argv.index("--json")
            out = sys.argv[j + 1] if j + 1 < len(sys.argv) else "out.json"
        snap = None
        if "--snap" in sys.argv:
            k = sys.argv.index("--snap")
            snap = sys.argv[k + 1] if k + 1 < len(sys.argv) else "snap.json"
        run_replay(path, out, snap)
        return

    if http_mode():
        c = _cfg()
        if not (c.get("emby_host") and c.get("emby_api_key")):
            print("[采集器] 既没有 EMBY_SSH_PASS，也没有可用的 emby_host / emby_api_key，"
                  "无法读取 Emby 日志", flush=True)
            sys.exit(2)
        print("[采集器] HTTP 模式：通过 Emby /System/Logs 增量读取访问日志（无需 SSH）", flush=True)
    elif not SSH_PASS:
        print("[采集器] 缺少 EMBY_SSH_PASS，读不到 Emby 日志。请在 "
              "/opt/req-collector/collector.env 里配置（systemd EnvironmentFile 注入）",
              flush=True)
        sys.exit(2)

    if "--dry-run" in sys.argv:
        i = sys.argv.index("--dry-run")
        m = 10
        if i + 1 < len(sys.argv):
            try:
                m = float(sys.argv[i + 1])
            except ValueError:
                pass
        bf = 0
        if "--backfill" in sys.argv:
            j = sys.argv.index("--backfill")
            if j + 1 < len(sys.argv):
                try:
                    bf = int(sys.argv[j + 1])
                except ValueError:
                    pass
        run_dry(m, bf)
        return
    run_live()


if __name__ == "__main__":
    main()
