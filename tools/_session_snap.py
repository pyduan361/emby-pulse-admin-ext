#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Emby 会话快照 + IP/播放器→用户 映射源。

背景：日志归因里有 73% 只能靠 IP 指纹，其中一部分 IP 是服务器自身地址
（走 :9532 被反代改写），单看日志永远不知道是谁。Emby 的 /Sessions 里
有 UserId/UserName/Client/DeviceName/NowPlayingItem，是唯一的权威映射源。

三条映射路径，按可靠性排序：
  1. ItemId —— 日志 /Items/{id}/PlaybackInfo 与会话 NowPlayingItem.Id 相同，
     同一条目同一时刻通常只有一个人在看，最准。
  2. 真实 IP —— 会话 RemoteEndPoint 与日志 Source Ip 相同（仅反代外的直连）。
  3. 播放器名 —— 本机 IP 那批只剩 Client 名可用，仅在「该时刻只有一个人
     用这款播放器」时采信，多人同名则判为歧义，不硬猜。

用法：
  python3 _session_snap.py --dump          # 拉一次，打印快照与映射统计
  python3 _session_snap.py --dump --json f  # 顺便导出脱敏快照，供离线回放
"""
import hashlib
import json
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

CONFIG = "/opt/ep-ext-new/config/config.json"
ACTIVE_MIN = 10          # 非播放中的会话，只留最近 10 分钟活跃的
LEARN_TTL = 3600         # actor→用户 的学习结果保留 1 小时（够一整部片）
SKEW_SEC = 900           # 日志时间与快照时间差超过 15 分钟就不做映射
# 分钟戳一律按北京时间写。采集器跑在宿主机 cron 里，宿主机 TZ 常常是 UTC，
# 直接用 fromtimestamp() 会写出 UTC 分钟，而 req_min 来自 Emby 日志是本地时间，
# 两边差 8 小时 → 面板里「按同分钟在线会话反查账号」永远对不上。
CST = timezone(timedelta(hours=8))

LOCAL_IPS = {"103.236.99.177"}


def _read_cfg():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f) or {}


def load_cfgs():
    """所有配置完整的 Emby 实例：[(台号, host, api_key), ...]，常规台在前。

    共享号检测要「两台合并统计」，会话快照必须两台都采、每行带台号 srv；
    只配了常规台时列表只有一项，行为与升级前一致。
    """
    d = _read_cfg()
    out = []
    for srv, hk, kk in (("1", "emby_host", "emby_api_key"),
                        ("2", "emby2_host", "emby2_api_key")):
        host = (d.get(hk) or "").strip().rstrip("/")
        key = (d.get(kk) or "").strip()
        if host and key:
            out.append((srv, host, key))
    return out


def load_cfg():
    """常规台 (host, api_key)；兼容旧调用。"""
    cfgs = load_cfgs()
    if not cfgs:
        return "", ""
    return cfgs[0][1], cfgs[0][2]


def _pick_server(server=None):
    if server:
        srv, host, key = (list(server) + ["", "", ""])[:3]
        return str(srv or "1"), (host or "").strip().rstrip("/"), (key or "").strip()
    cfgs = load_cfgs()
    if not cfgs:
        return "", "", ""
    return cfgs[0]


def fetch(timeout=30, server=None):
    """拉某台 Emby 的 /Sessions（server 缺省 = 常规台）。"""
    import gzip as _gz

    srv, host, key = _pick_server(server)
    if not (host and key):
        raise RuntimeError("emby_host / emby_api_key 缺失（台 %s）" % (srv or "?"))
    req = urllib.request.Request(host + "/emby/Sessions", headers={
        "X-Emby-Token": key, "Accept": "application/json",
        "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = _gz.decompress(raw)
        return json.loads(raw.decode("utf-8") or "[]")


def fetch_devices(timeout=40, server=None):
    """拉某台 Emby 的 /Devices —— 全站设备历史（实测 2148 台，含 LastUserId/LastUserName）。

    这是比「此刻在线」强得多的映射源：设备是持久对象，一个人昨天用的
    设备今天还是他的。会话快照只能认当前在线的人，历史请求永远补不回来，
    /Devices 正好补上这个缺口。
    """
    import gzip as _gz

    srv, host, key = _pick_server(server)
    if not (host and key):
        raise RuntimeError("emby_host / emby_api_key 缺失（台 %s）" % (srv or "?"))
    req = urllib.request.Request(host + "/emby/Devices", headers={
        "X-Emby-Token": key, "Accept": "application/json",
        "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = _gz.decompress(raw)
    j = json.loads(raw.decode("utf-8") or "{}")
    return j.get("Items") if isinstance(j, dict) else (j or [])


def build_dev(items):
    """设备历史 -> 映射行。只有同时具备 DeviceId 和 LastUserId 的才有归属意义。"""
    rows = []
    for x in items:
        did = (x.get("ReportedDeviceId") or "").strip()
        uid = (x.get("LastUserId") or "").strip()
        if not (did and uid):
            continue
        rows.append({
            "did": did,
            "uid": uid,
            "un": (x.get("LastUserName") or "")[:32],
            "app": (x.get("AppName") or "")[:24],
            # 版本号是「设备归属」之外最有用的字段：日志里没 UA 的请求，
            # 靠它才能显示成 "HosPlayer 1.2.5" 而不是一根横线。
            "av": (x.get("AppVersion") or "")[:16],
            "last": (x.get("DateLastActivity") or "")[:19],
            "iph": ip_hash(x.get("IpAddress")) if x.get("IpAddress") else "",
        })
    return rows


def ip_hash(ip):
    return hashlib.sha1(("ip|%s" % ip).encode()).hexdigest()[:12]


def _age_min(ts, now):
    """LastActivityDate -> 距今分钟数。解析不了就当成很旧。"""
    t = (ts or "")[:19]
    if not t:
        return 99999.0
    try:
        dt = datetime.strptime(t, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return (now - dt.timestamp()) / 60.0
    except Exception:
        return 99999.0


def build(sessions, now=None, srv="1"):
    """挑出值得落库的会话，返回带明文 IP、台号 srv 的中间行（上报前要脱敏）。"""
    now = now or time.time()
    rows = []
    for s in sessions:
        uid = s.get("UserId") or ""
        if not uid:                      # 面板/匿名会话，无归属意义
            continue
        npi = s.get("NowPlayingItem") or {}
        ps = s.get("PlayState") or {}
        am = _age_min(s.get("LastActivityDate"), now)
        playing = bool(npi.get("Id"))
        if not playing and am > ACTIVE_MIN:
            continue                     # 787 个会话里绝大多数是僵尸
        ip = s.get("RemoteEndPoint") or ""
        rows.append({
            "m": datetime.fromtimestamp(now, CST).strftime("%Y-%m-%d %H:%M"),
            "sid": s.get("Id") or "",
            "srv": str(srv or "1"),
            "uid": uid,
            "un": s.get("UserName") or "",
            "did": s.get("DeviceId") or "",
            "dn": s.get("DeviceName") or "",
            "cl": s.get("Client") or "",
            "ver": s.get("ApplicationVersion") or "",
            "iid": str(npi.get("Id") or ""),
            "ity": npi.get("Type") or "",
            "inm": (npi.get("Name") or "")[:80],
            "sn": (npi.get("SeriesName") or "")[:60],
            "meth": ps.get("PlayMethod") or "",
            "br": int(npi.get("Bitrate") or 0),
            "w": int(npi.get("Width") or 0),
            "h": int(npi.get("Height") or 0),
            "pz": 1 if ps.get("IsPaused") else 0,
            "pos": int((ps.get("PositionTicks") or 0) // 10000000),
            "am": int(am) if am < 99999 else -1,
            "_ip": ip,
        })
    return rows


def public(rows):
    """去掉明文 IP，只留哈希与本机标记。"""
    out = []
    for r in rows:
        d = {k: v for k, v in r.items() if k != "_ip"}
        ip = r.get("_ip") or ""
        d["iph"] = ip_hash(ip) if ip else ""
        d["loc"] = 1 if ip in LOCAL_IPS else 0
        out.append(d)
    return out


class SessionMap:
    """把日志里的 actor 提升为真实用户。

    resolve 返回 (actor, how)，how 用于统计各条路径的贡献：
      item / ip / client / learn 是命中来源，amb 是「同名多人，拒绝猜」。
    """

    def __init__(self):
        self.by_ip = {}
        self.by_client = {}
        self.by_item = {}
        self.by_did = {}
        self.by_did_past = {}
        self.by_iph = {}
        self.dev_app = {}
        self.uid_name = {}
        self.learn = {}
        self._sess_rows = []
        self.loaded_at = 0
        self.dev_at = 0

    def load(self, rows, now=None):
        """rows 带 _ip 或 iph 均可建 IP 索引（离线用脱敏快照，只有 iph）。"""
        ip, cl, it, did = {}, {}, {}, {}
        for r in rows:
            u = r["uid"]
            raw = r.get("_ip") or ""
            h = ip_hash(raw) if raw else (r.get("iph") or "")
            if h:
                ip.setdefault(h, set()).add(u)
            name = (r.get("cl") or "").strip().lower()
            if name:
                cl.setdefault(name, set()).add(u)
                # 日志 UA 常带后缀（Rex-Standard），会话 Client 只有主名（Rex），
                # 两个 key 都注册，匹配时先全名后主名。
                head = name.split("-")[0].strip()
                if head and head != name:
                    cl.setdefault(head, set()).add(u)
            if r.get("iid"):
                it.setdefault(str(r["iid"]), set()).add(u)
            if r.get("did"):
                did.setdefault(str(r["did"]), set()).add(u)
        self.by_ip, self.by_client, self.by_item, self.by_did = ip, cl, it, did
        self._sess_rows = rows
        self.loaded_at = now or time.time()
        return self

    def _one(self, m, k):
        s = m.get(k) or ()
        return next(iter(s)) if len(s) == 1 else None

    def load_devices(self, rows, now=None):
        """装载 /Devices 历史设备映射。

        同一 DeviceId 若出现多条（实测为 0），取最后活动更晚的那条。
        注意：不能用 DateLastActivity 做时效门槛——AfuseKt 这类播放器
        根本不上报活动时间，字段停在半个月前而人一直在用（已验证）。

        除了 did 索引，还建 ip_hash → uid 索引：会话快照只覆盖「此刻在线」，
        而 /Devices 带 IpAddress（实测 2147 台里绝大多数有），是补全
        「IP 指纹 → 人」的唯一持久来源。
        """
        d = {}
        for r in rows:
            did = r["did"]
            cur = d.get(did)
            if cur is None or (r.get("last") or "") > (cur.get("last") or ""):
                d[did] = r
        self.by_did_past = d

        # ip_hash -> {uid}：只为「显示归属」服务，绝不拿来改写 actor，
        # 否则一个 NAT 出口会把几个人的计数合并成一个。
        iph, app, nm = {}, {}, {}
        for r in d.values():
            if r.get("iph"):
                iph.setdefault(r["iph"], set()).add(r["uid"])
            if r.get("uid") and r.get("un"):
                nm[r["uid"]] = r["un"]
            if r.get("did") and r.get("app"):
                app[r["did"]] = (r["app"], r.get("av") or "")
        self.by_iph = iph
        self.dev_app = app
        self.uid_name = nm
        self.dev_at = now or time.time()
        return self

    def who(self, act, did="", ip=""):
        """给一行请求找「显示用的」用户与播放器，不改 actor 身份。

        返回 (uname, app, ver, src)：
          src = 'uid'  UserId 直取
                'did'  设备 ID 命中（/Devices 或在线会话）
                'iph'  源 IP 命中设备历史（可能 NAT 共用，标记出来）
                ''     都没命中
        """
        uid = ""
        src = ""
        if act.startswith("u:"):
            uid, src = act[2:], "uid"
        elif act.startswith("d:"):
            e = self.by_did_past.get(act[2:]) or {}
            uid, src = (e.get("uid") or ""), ("did" if e else "")
            if not uid:
                uid = self._one(self.by_did, act[2:]) or ""
                src = "did" if uid else ""
        if not uid and did:
            e = self.by_did_past.get(str(did)) or {}
            uid, src = (e.get("uid") or ""), ("did" if uid else "")
            if not uid:
                uid = self._one(self.by_did, str(did)) or ""
                src = "did" if uid else ""
        if not uid and ip:
            # 只在对上唯一账号时才标 iph。以前无论命中与否都写 "iph"，
            # 结果「没认出来」的行也带着「设备历史推断」的来源标记，
            # 前端和审计都会被这个假来源误导。
            hit = self._one(self.by_iph, ip_hash(ip)) or ""
            if hit:
                uid, src = hit, "iph"

        uname = self.uid_name.get(uid, "") if uid else ""
        if not uname and uid:
            uname = self._sess_name(uid)
        app = ver = ""
        if did:
            app, ver = self.dev_app.get(str(did), ("", ""))
        if not app and uid:
            app, ver = self._sess_client(uid)
        return uname, app, ver, src

    def _sess_name(self, uid):
        for r in (self._sess_rows or ()):
            if r.get("uid") == uid and r.get("un"):
                return r["un"]
        return ""

    def _sess_client(self, uid):
        for r in (self._sess_rows or ()):
            if r.get("uid") == uid and r.get("cl"):
                return r["cl"], r.get("ver") or ""
        return "", ""

    def _dev_hist(self, did):
        """设备历史归属。与会话快照不同，这是持久事实，不受时间跨度限制。"""
        e = self.by_did_past.get(str(did)) if did else None
        return e["uid"] if e else None

    def resolve(self, act, name="", iid="", ip="", did="", now=None, ts=None):
        """ts 是日志记录的 epoch 时间；与快照时间差太多时拒绝「会话」映射。

        离线回放最容易在这里出错：拿「此刻」的会话去认三小时前的人，
        播放器名相同就硬认，结果全是错的。宁可报 skew 也不给假数字。

        /Devices 是例外：它记录的是设备持久归属，且经 9/9 交叉验证与日志
        UserId 完全一致，跨期仍然可信，所以 skew 保护只拦会话链。

        可靠性顺序：设备ID(在线) > 设备ID(历史) > 条目 > 真实IP > 播放器名。
        """
        now = now or time.time()
        if act.startswith("u:") or act.startswith("s:"):
            return act, "given"

        hit = self.learn.get(act)
        if hit and now - hit[1] < LEARN_TTL:
            return "u:" + hit[0], "learn"

        stale = bool(ts is not None and self.loaded_at
                     and abs(ts - self.loaded_at) > SKEW_SEC)
        if stale:
            uid = self._dev_hist(did)
            if uid:
                self.learn[act] = (uid, now)
                return "u:" + uid, "dev_hist"
            return act, "skew"

        uid, how = None, ""
        if did:
            uid = self._one(self.by_did, str(did))
            how = "device" if uid else ""
        if not uid and did:
            uid = self._dev_hist(did)
            how = "dev_hist" if uid else ""
        if not uid and iid:
            uid = self._one(self.by_item, str(iid))
            how = "item" if uid else ""
        if not uid and ip:
            uid = self._one(self.by_ip, ip_hash(ip))
            how = "ip" if uid else ""
        if not uid and name:
            uid = self._one(self.by_client, name.lower())
            how = "client" if uid else "amb"

        if uid:
            self.learn[act] = (uid, now)
            return "u:" + uid, how
        return act, how or "none"

    def stats(self):
        return {"ip": len(self.by_ip), "client": len(self.by_client),
                "item": len(self.by_item), "did": len(self.by_did),
                "did_past": len(self.by_did_past), "learn": len(self.learn)}


def report(sessions, rows, pub, mp):
    L = []
    A = L.append
    A("=== 会话快照 ===")
    A("Emby 返回会话 %d · 落库 %d（播放中或 %d 分钟内活跃）"
      % (len(sessions), len(rows), ACTIVE_MIN))
    by_srv = {}
    for r in rows:
        by_srv[r.get("srv") or "1"] = by_srv.get(r.get("srv") or "1", 0) + 1
    if by_srv:
        A("按台落库： " + " · ".join("台%s %d 条" % (k, by_srv[k]) for k in sorted(by_srv)))
    playing = sum(1 for r in rows if r["iid"])
    A("其中正在播放 %d · 在线未播 %d" % (playing, len(rows) - playing))
    A("RemoteEndPoint 为本机: %d / %d"
      % (sum(1 for r in pub if r["loc"]), len(pub)))
    A("")
    A("-- 映射索引 --")
    st = mp.stats()
    A("在线会话： 真实 IP %d · 播放器名 %d · 条目 %d · 设备 ID %d"
      % (st["ip"], st["client"], st["item"], st["did"]))
    A("设备历史： %d 台（来自 /Devices）" % st["did_past"])
    dup = {k: len(v) for k, v in mp.by_client.items() if len(v) > 1}
    if dup:
        A("同名多人（会判歧义）: %s" % ", ".join("%s×%d" % (k, v) for k, v in
                                          sorted(dup.items(), key=lambda x: -x[1])[:6]))
    A("")
    A("-- 在线用户 --")
    seen = {}
    for r in rows:
        d = seen.setdefault(r["uid"], {"un": r["un"], "cl": set(), "n": 0})
        d["cl"].add("%s %s" % (r["cl"], r["ver"]))
        d["n"] += 1
    for uid, d in list(seen.items())[:20]:
        A("  %-14s %-3d %s" % ((d["un"] or uid[:8])[:14], d["n"],
                               ",".join(sorted(d["cl"]))[:60]))
    return "\n".join(L)


def main():
    cfgs = load_cfgs()
    if not cfgs:
        raise SystemExit("没有配置完整的 Emby 实例（emby_host/emby_api_key）")
    sessions = []
    rows = []
    for srv, host, key in cfgs:
        ss = fetch(server=(srv, host, key))
        sessions.extend(ss)
        rows.extend(build(ss, srv=srv))
    pub = public(rows)
    # 请求日志归因只针对常规台，映射索引只吃常规台的会话，避免追新台同名播放器造成歧义
    mp = SessionMap().load([r for r in rows if r.get("srv") == "1"])

    devs = []
    if "--dump" in sys.argv or "--devices" in sys.argv:
        try:
            devs = build_dev(fetch_devices())
            mp.load_devices(devs, time.time())
        except Exception as e:
            print("设备历史拉取失败 %s: %s" % (type(e).__name__, e), flush=True)

    if "--dump" in sys.argv:
        print(report(sessions, rows, pub, mp))
        if "--json" in sys.argv:
            i = sys.argv.index("--json")
            p = sys.argv[i + 1] if i + 1 < len(sys.argv) else "snap.json"
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"at": int(time.time()), "rows": pub, "devs": devs},
                          f, ensure_ascii=False)
            print("\n脱敏快照已写入 %s（会话 %d 行 · 设备 %d 行）"
                  % (p, len(pub), len(devs)))
    else:
        print(json.dumps({"rows": pub, "devs": devs}, ensure_ascii=False))


if __name__ == "__main__":
    main()
