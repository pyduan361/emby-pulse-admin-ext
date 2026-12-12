#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""attrfix —— Emby 访问日志「归因埋点」修复、历史补全与逐条审计工具。

解决的三个具体缺口（都在真实日志里验证过）：

  1. UserId 只认「?UserId=」一种写法，漏掉 /Users/<uid>/ 路径段、
     X-Emby-Authorization 头、大写 hex，导致 uid 召回率少一半。
     → 由 _req_parse.py 的 UID_PATS 统一修掉；本工具用 replay 验证覆盖率。
  2. 孤儿响应（只有 Response 行）天生没有 UA/DeviceId，被一律记成「未知」。
     → _req_parse.iter_records 增加 Ctx 缓存，按 uid → did → ip(限时) 补全，
       并把补全来源写进 ua_src / inferred，绝不把推断当成事实。
  3. req_min / req_evt 只存 un（显示名）不存 uid，同名、改名、销号三种情况
     在库里分不开，会员页也只能靠显示名做归属。
     → migrate 补 uid 列与索引，backfill 用「actor 前缀 → 设备表 → 唯一用户名」
       三级确定性回填，audit 输出每条 actor 的身份判断与证据。

用法（全部子命令都支持 --help）：

    python attrfix.py selftest                      # 内置用例，不碰线上任何东西
    python attrfix.py replay emby.log --top 30      # 离线回放，看覆盖率
    python attrfix.py migrate  --db data.db --check # 只检查表结构
    python attrfix.py migrate  --db data.db --apply # 补 uid 列/索引（幂等）
    python attrfix.py backfill --db data.db         # 默认 dry-run，只报数
    python attrfix.py backfill --db data.db --apply # 真正写库（先自动备份）
    python attrfix.py audit    --db data.db --hours 24 --html audit.html
    python attrfix.py audit    --db data.db --from "2026-12-11 00:00" --to "2026-12-12 00:00"

退出码：0 成功；1 参数/环境错误；2 数据不足或校验不通过。

默认假设（未在需求中明确的部分）：
  * 数据库是 SQLite，路径由 --db 或环境变量 REQ_DB 给出；不传就尝试从
    app.core.config 读 DB_PATH（在面板项目目录里跑时可用）。
  * 审计窗口默认「库里最后一个分钟往前推 24 小时」，而不是墙钟时间——
    采集器停摆时，按墙钟算会得到一张空表，看起来像「没有异常」。
  * 身份名称优先取 users.json（--users，Emby /Users 的导出），
    其次 dev_map.username，再次 session_snap.username；都没有就写「未知账号」，
    不拿显示名反推账号，避免同名串人。
  * 任何写操作先备份为 <db>.bak-YYYYmmddHHMMSS，失败即中止，不留半成品。
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile

# 允许直接从仓库根目录或 _deploy/ 目录运行
_HERE = os.path.dirname(os.path.abspath(__file__))
for _p in (_HERE, os.path.dirname(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from _req_parse import clean, iter_records, parse_line, report as fmt_report, summarize
    _PARSE_ERR = None
except Exception as _e:                                  # pragma: no cover
    # migrate/backfill/audit 只跟数据库打交道，不该被解析器的缺失拖住：
    # 服务器上常常只把本文件丢进 /tmp 就跑，这时 replay/selftest 才需要报错。
    _PARSE_ERR = _e

TS_FMT = "%Y-%m-%d %H:%M"
LEVEL = {"A": "A 直接命中", "B": "B 唯一反解", "C": "C 推断", "D": "D 无法确认"}


# ---------------------------------------------------------------- 基础设施

class Fail(Exception):
    """带退出码的业务异常，避免到处 sys.exit。"""

    def __init__(self, msg, code=1):
        super().__init__(msg)
        self.code = code


def log(msg):
    sys.stderr.write("[attrfix] %s\n" % msg)


def open_db(path, ro=False):
    if not path:
        raise Fail("缺少 --db（或设置环境变量 REQ_DB）", 1)
    if not os.path.exists(path):
        raise Fail("数据库不存在：%s" % path, 1)
    if ro:
        conn = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
    else:
        conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def table_cols(conn, table):
    try:
        return [str(r[1]) for r in conn.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return []


def has_table(conn, table):
    r = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                     (table,)).fetchone()
    return bool(r)


def backup_db(path):
    dst = "%s.bak-%s" % (path, dt.datetime.now().strftime("%Y%m%d%H%M%S"))
    shutil.copy2(path, dst)
    return dst


def atomic_write(path, text):
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ip_hash(ip):
    """与 _session_snap.ip_hash 完全一致，用来把明文 IP 对到 dev_map。"""
    return hashlib.sha1(("ip|%s" % ip).encode()).hexdigest()[:12]


# ---------------------------------------------------------------- 1. selftest

_SELF_LINES = [
    # 查询参数（小写 hex，v2 唯一认得的一种）
    "2026-12-12 07:00:01.100 Info SessionManager-AAA:00000001: http/1.1 GET "
    "http://em.top/emby/Items/1?UserId=0123456789abcdef0123456789abcdef"
    "&DeviceId=DEV-AAA. Source Ip: 1.1.1.1, UserAgent: HosPlayer/1.2.5",
    # 路径段 + 大写 hex（v2 漏）
    "2026-12-12 07:00:02.100 Info PlaystateService-BBB:00000002: http/1.1 POST "
    "http://em.top/emby/Users/ABCDEF0123456789ABCDEF0123456789/PlayedItems/9. "
    "Source Ip: 2.2.2.2, UserAgent: EplayerX/2.0",
    # 授权头（v2 漏）
    "2026-12-12 07:00:03.100 Info SessionManager-CCC:00000003: http/1.1 GET "
    "http://em.top/emby/System/Info. Source Ip: 3.3.3.3, "
    "UserAgent: Rex-Standard/1.0, X-Emby-Authorization: MediaBrowser "
    "UserId=\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\", Client=\"Rex\", DeviceId=\"DEV-CCC\"",
    # 零宽字符 + 孤儿响应 + 路径段带 uid（Emby 只在这一侧回显完整 URL）
    "2026-12-12 07:00:04.100 Info ImageService-DDD:00000004: http/1.1 Response 500 "
    "to \u200b\u200c4.4.4.4\u200d. Time: 2ms. GET "
    "http://\u200bem.top/emby/Users/c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0c0/Items/77/Images/Primary"
    "?maxWidth=400",
    # 无任何特征的孤儿响应（应记为未知，而不是瞎猜）
    "2026-12-12 07:00:05.100 Info ImageService-EEE:00000005: http/1.1 Response 404 "
    "to 5.5.5.5. Time: 1ms. GET http://em.top/emby/Items/88/Images/Primary",
    # 同 IP 后续请求带 UA，应能把上一条 5.5.5.5 的孤儿响应补出来
    "2026-12-12 07:00:30.100 Info SessionManager-FFF:00000006: http/1.1 GET "
    "http://em.top/emby/Users/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/Items. "
    "Source Ip: 5.5.5.5, UserAgent: Forward-Standard/1.3.18",
    # 反面用例：接口名长得像 uid，不能被当成账号
    "2026-12-12 07:01:00.100 Info SessionManager-GGG:00000007: http/1.1 POST "
    "http://em.top/emby/Users/AuthenticateByName. "
    "Source Ip: 6.6.6.6, UserAgent: HosPlayer/1.2.5",
]


def _need_parse():
    if _PARSE_ERR:
        raise Fail("该子命令需要 _req_parse.py（与 attrfix.py 同目录或在其父目录）：%s"
                   % _PARSE_ERR, 1)


def cmd_selftest(args):
    _need_parse()
    ok, bad = 0, []

    def chk(name, cond, detail=""):
        nonlocal ok
        if cond:
            ok += 1
            print("  ✓ %s" % name)
        else:
            bad.append("%s %s" % (name, detail))
            print("  ✗ %s  %s" % (name, detail))

    recs = [parse_line(x) for x in _SELF_LINES]
    chk("全部 6 行都能解析", all(recs), [i for i, r in enumerate(recs) if not r])

    r0, r1, r2 = recs[0], recs[1], recs[2]
    chk("查询参数 uid", r0["uid"] == "0123456789abcdef0123456789abcdef", r0["uid"])
    chk("查询参数 deviceId", r0["did"] == "DEV-AAA", r0["did"])
    chk("路径段 + 大写 uid", r1["uid"] == "ABCDEF0123456789ABCDEF0123456789", r1["uid"])
    chk("授权头 uid", r2["uid"] == "a" * 32, r2["uid"])
    chk("授权头 deviceId", r2["did"] == "DEV-CCC", r2["did"])

    r3 = recs[3]
    chk("零宽字符已清洗（IP 干净）", r3["ip"] == "4.4.4.4", repr(r3["ip"]))
    chk("孤儿响应被识别", r3["kind"] == "resp")

    r6 = parse_line(_SELF_LINES[6])
    chk("接口名不当 uid（AuthenticateByName）", r6 and r6["uid"] == "",
        r6["uid"] if r6 else "unparsed")

    st = {}
    out = list(iter_records(iter(_SELF_LINES), st))
    orph = [r for r in out if r.get("orphan")]
    chk("孤儿响应计数 = 2", len(orph) == 2, len(orph))
    chk("孤儿响应带上 uid（来自路径）", any(r["uid"] for r in orph))
    # 5.5.5.5 的那条在 30 秒后被同 IP 的请求补出 UA（ts 只精确到分钟，
    # 所以按 IP 取记录，不按秒取）
    e = [r for r in out if r["ip"] == "5.5.5.5" and r.get("orphan")]
    chk("同 IP 限时补全生效", bool(e) and e[0]["name"] == "Forward-Standard",
        e[0]["name"] if e else "missing")
    chk("补全标记为 inferred", bool(e) and "ua:ip" in (e[0].get("inferred") or []))
    chk("4.4.4.4 那条不该被瞎补", not [r for r in orph
                                       if r["ip"] == "4.4.4.4" and r["name"] not in ("", "未知")])
    chk("孤儿响应统计写入 st", st.get("orphan_resp") == 2, st.get("orphan_resp"))

    # 缓存过期不该补：把同一条消息放到 2 小时后
    stale = _SELF_LINES[:5] + [_SELF_LINES[5].replace("07:00:30", "09:00:30")]
    out2 = list(iter_records(iter(stale), {}))
    e2 = [r for r in out2 if r["ip"] == "5.5.5.5" and r.get("orphan")]
    chk("超过 TTL 不做 IP 推断", bool(e2) and e2[0]["name"] in ("", "未知"),
        e2[0]["name"] if e2 else "missing")

    # 会员页/嫌疑榜依赖的字段必须存在
    need = {"ts", "ip", "ms", "code", "path", "cls", "uid", "did", "name",
            "ver", "iid", "kind", "orphan", "inferred"}
    chk("记录字段完整", need <= set(out[0].keys()), need - set(out[0].keys()))

    print("\nselftest: %d passed, %d failed" % (ok, len(bad)))
    if bad:
        for b in bad:
            print("  - " + b)
        raise Fail("自检未通过", 2)
    return 0


# ---------------------------------------------------------------- 2. replay

def cmd_replay(args):
    _need_parse()
    if not os.path.exists(args.file):
        raise Fail("日志文件不存在：%s" % args.file, 1)
    st = {"lines": 0, "parsed": 0, "req": 0, "resp": 0, "paired": 0,
          "orphan_req": 0, "orphan_resp": 0,
          "biz_play": 0, "biz_err": 0, "biz_other": 0}
    max_bytes = int(args.max_mb * 1024 * 1024) if args.max_mb else 0
    f = open(args.file, "r", encoding="utf-8", errors="replace")
    try:
        if max_bytes:
            f = _Tail(f, max_bytes)
        recs = list(iter_records(f, st))
    finally:
        f.close()
    if not recs:
        raise Fail("没有解析到任何访问日志行，确认文件是否是 embyserver.txt", 2)

    s = summarize(recs, st)
    print(fmt_report(s, args.file))

    # 请求频率排行（按 actor），附带本次回放里能看到的身份线索
    agg = {}
    for r in recs:
        key = (r["uid"] and "u:" + r["uid"]) or (r["did"] and "d:" + str(r["did"])) \
            or (r["ip"] and "i:%s|%s" % (r["ip"], r["name"] or "?")) or "x:none"
        d = agg.setdefault(key, {"c": 0, "err": 0, "slow": 0, "ua": {}, "ip": set()})
        d["c"] += 1
        d["err"] += 1 if r["code"] >= 500 else 0
        d["slow"] += 1 if r["ms"] >= 3000 else 0
        if r["name"] and r["name"] != "未知":
            d["ua"][r["name"] + (" " + r["ver"] if r["ver"] else "")] = 1
        if r["ip"]:
            d["ip"].add(r["ip"])

    print("\n-- 请求频率排行 Top %d --" % args.top)
    print("%-46s %7s %6s %6s  %s" % ("actor", "请求", "5xx", "慢", "播放器 / 出口IP数"))
    for k, v in sorted(agg.items(), key=lambda x: -x[1]["c"])[:args.top]:
        ua = ",".join(sorted(v["ua"]))[:28] or "-"
        print("%-46s %7d %6d %6d  %s / %d" % (k[:46], v["c"], v["err"], v["slow"],
                                              ua, len(v["ip"])))

    if args.json:
        payload = {"stat": st, "summary": {k: v for k, v in s.items()
                                           if k not in ("cls", "names", "vers", "minutes")},
                   "actors": [{"actor": k, "cnt": v["c"], "err": v["err"],
                               "slow": v["slow"], "ua": sorted(v["ua"]),
                               "ip_n": len(v["ip"])}
                              for k, v in sorted(agg.items(), key=lambda x: -x[1]["c"])]}
        atomic_write(args.json, json.dumps(payload, ensure_ascii=False, indent=2))
        log("JSON 已写入 %s" % args.json)
    return 0


class _Tail:
    """只读文件末尾 N 字节，避免把 100MB 日志整个读进内存。"""

    def __init__(self, f, nbytes):
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - nbytes))
        if size > nbytes:
            f.readline()          # 丢掉被截断的半行
        self.f = f

    def __iter__(self):
        return iter(self.f)

    def close(self):
        pass


# ---------------------------------------------------------------- 3. migrate

MIGRATIONS = (
    ("req_min", "uid", "ALTER TABLE req_min ADD COLUMN uid TEXT NOT NULL DEFAULT ''"),
    ("req_evt", "uid", "ALTER TABLE req_evt ADD COLUMN uid TEXT NOT NULL DEFAULT ''"),
)
INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_req_min_uid ON req_min(uid, minute)",
    "CREATE INDEX IF NOT EXISTS idx_req_evt_uid ON req_evt(uid, ts)",
)


def cmd_migrate(args):
    conn = open_db(args.db)
    try:
        if not has_table(conn, "req_min"):
            raise Fail("库里没有 req_min 表，确认 --db 指向面板数据库", 2)
        todo = []
        for tbl, col, ddl in MIGRATIONS:
            cols = table_cols(conn, tbl)
            if not cols:
                log("跳过 %s（表不存在）" % tbl)
                continue
            if col not in cols:
                todo.append((tbl, col, ddl))
        if not todo:
            print("表结构已是最新：req_min/req_evt 均有 uid 列")
            print("无需迁移；历史行可直接跑 backfill。")
            return 0
        for tbl, col, _ in todo:
            print("待执行：%s 增加 %s" % (tbl, col))
        if not args.apply:
            print("\n（dry-run，未写库；确认后加 --apply）")
            return 0

        bak = backup_db(args.db)
        print("已备份：%s" % bak)
        for tbl, col, ddl in todo:
            conn.execute(ddl)
            print("已加列：%s.%s" % (tbl, col))
        for idx in INDEXES:
            try:
                conn.execute(idx)
            except sqlite3.Error as e:
                log("索引跳过：%s" % e)
        conn.commit()
        print("迁移完成。历史行 uid 为空，下一步跑 backfill。")
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 4. backfill

def _unambiguous_names(conn):
    """显示名 → uid，只保留「全局唯一」的映射。

    Emby 允许重名；同名映射到多个 uid 时必须整条丢弃，否则回填就是造数据。
    """
    m = {}
    try:
        rows = conn.execute(
            "SELECT lower(username) n, user_id, COUNT(DISTINCT user_id) k "
            "FROM dev_map WHERE username IS NOT NULL AND username != '' "
            "GROUP BY lower(username)").fetchall()
    except sqlite3.Error:
        return m
    for r in rows:
        if int(r["k"] or 0) == 1 and r["user_id"]:
            m[str(r["n"])] = str(r["user_id"])
    return m


def cmd_backfill(args):
    """按「actor 前缀 → 设备表 → 唯一显示名」三级确定性规则回填 uid。

    每条规则都写成 (表, 名称, SET 子句, WHERE 子句)，UPDATE 与 COUNT 用同一份
    WHERE 组合出来，保证「报多少行就改多少行」——早先版本靠字符串截取 WHERE，
    遇到带子查询的 SET 会截错位置，报数全为 0，容易让人误判成「没数据可补」。
    """
    conn = open_db(args.db)
    try:
        if "uid" not in table_cols(conn, "req_min"):
            raise Fail("req_min 还没有 uid 列，先跑 migrate --apply", 2)
        rules = []

        # ① actor 自带账号：u:<uid>，100% 确定，不需要任何外部表
        for tbl in ("req_min", "req_evt"):
            rules.append((tbl, "u: 前缀直取", "uid = substr(actor, 3)",
                          "(uid IS NULL OR uid = '') AND actor LIKE 'u:%' "
                          "AND length(actor) >= 10"))

        # ② 设备 → 账号：dev_map 是 Emby /Devices 的落地表，设备唯一
        if has_table(conn, "dev_map"):
            for tbl in ("req_min", "req_evt"):
                dev = ("(SELECT d.user_id FROM dev_map d "
                       "WHERE d.device_id = substr(%s.actor, 3))" % tbl)
                rules.append((tbl, "设备表反查", "uid = " + dev,
                              "(uid IS NULL OR uid = '') AND actor LIKE 'd:%%' "
                              "AND EXISTS (SELECT 1 FROM dev_map d "
                              "WHERE d.device_id = substr(%s.actor, 3))" % tbl))

        # ③ 唯一显示名 → 账号：仅当该名字在 dev_map 里只对应一个 uid
        names = _unambiguous_names(conn)
        if names:
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _nm(n TEXT PRIMARY KEY, u TEXT)")
            conn.execute("DELETE FROM _nm")
            conn.executemany("INSERT OR REPLACE INTO _nm(n,u) VALUES(?,?)",
                             list(names.items()))
            for tbl in ("req_min", "req_evt"):
                if "un" not in table_cols(conn, tbl):
                    continue
                rules.append((tbl, "唯一显示名反查",
                              "uid = (SELECT u FROM _nm WHERE n = lower(%s.un))" % tbl,
                              "(uid IS NULL OR uid = '') AND un != '' "
                              "AND EXISTS (SELECT 1 FROM _nm WHERE n = lower(%s.un))" % tbl))

        # 规则之间会互相影响（第①条补过的行，第③条就不该再算一次），
        # 所以真实跑一遍再决定提交还是回滚：dry-run 的数字与 --apply 完全一致，
        # 不会出现「报 180 行、实际改 121 行」这种吓人的偏差。
        bak = backup_db(args.db) if args.apply else ""
        if bak:
            print("已备份：%s" % bak)
        conn.execute("SAVEPOINT abf")
        done = 0
        try:
            for tbl, label, setsql, where in rules:
                cur = conn.execute("UPDATE %s SET %s WHERE %s" % (tbl, setsql, where))
                n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
                done += n
                print("%-8s %-14s %s %d 行"
                      % (tbl, label, "已回填" if args.apply else "将回填", n))
        finally:
            if args.apply:
                conn.execute("RELEASE abf")
                conn.commit()
            else:
                conn.execute("ROLLBACK TO abf")
                conn.execute("RELEASE abf")
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass

        if not args.apply:
            print("\n合计 %d 行（dry-run，已回滚；确认后加 --apply）" % done)
            return 0
        if done == 0:
            print("没有需要回填的行。")
            return 0
        print("回填完成，共 %d 行。抽查：SELECT actor,un,uid FROM req_min "
              "WHERE uid != '' LIMIT 5;" % done)
        return 0
    finally:
        conn.close()


# ---------------------------------------------------------------- 5. audit

class Resolver:
    """把 actor 字符串翻成「是谁」，并给出证据与置信度。

    只做确定性推导：
      u:  → 直接是 uid
      d:  → dev_map 的设备归属
      i:  → 用「已知 IP × 已知播放器名」重算指纹反解；唯一命中才算 B
      i:L → 反代改写 IP 的聚合桶，按播放器+版本归并，不冒充个人
    任何需要「猜」的场合都落到 C/D，并在 missing 里写清缺什么字段。
    """

    def __init__(self, conn, users=None):
        self.dev = {}
        self.names = {}
        self.ip2uids = {}
        self.ips = set()
        self.emby_users = users or {}
        if has_table(conn, "dev_map"):
            for r in conn.execute("SELECT device_id,user_id,username,app_name,"
                                  "last_activity,ip_hash FROM dev_map"):
                self.dev[str(r["device_id"])] = r
                if r["user_id"] and r["username"]:
                    self.names.setdefault(str(r["user_id"]), str(r["username"]))
        if has_table(conn, "session_snap"):
            for r in conn.execute("SELECT DISTINCT user_id,username FROM session_snap "
                                  "WHERE user_id IS NOT NULL AND user_id != ''"):
                if r["username"]:
                    self.names.setdefault(str(r["user_id"]), str(r["username"]))
            for r in conn.execute("SELECT DISTINCT remote_ip FROM session_snap "
                                  "WHERE remote_ip IS NOT NULL AND remote_ip != ''"):
                self.ips.add(str(r["remote_ip"]))
        for uid, nm in self.emby_users.items():
            if uid and nm:
                self.names[str(uid)] = str(nm)
        # 明文 IP → 可能属于哪些账号（多人为多义，只在唯一时采用）
        for ip in self.ips:
            h = ip_hash(ip)
            us = set()
            for r in self.dev.values():
                if r["ip_hash"] == h and r["user_id"]:
                    us.add(str(r["user_id"]))
            if us:
                self.ip2uids[ip] = us

    def name_of(self, uid):
        return self.names.get(str(uid), "")

    def resolve(self, actor, ua_names, ver_names):
        """返回 dict(lv, who, ev, missing, kind)。"""
        missing = []
        a = actor or ""
        if a.startswith("u:"):
            uid = a[2:]
            nm = self.name_of(uid)
            if nm:
                return self._r("A", "%s（%s…）" % (nm, uid[:8]), "日志直取 UserId",
                               [], "账号")
            return self._r("A", "未知账号（%s…）" % uid[:8], "日志直取 UserId，但库里/用户表无此 ID",
                           ["账号名称（Emby /Users 已删除或从未同步）"], "账号")

        if a.startswith("d:"):
            did = a[2:]
            r = self.dev.get(did)
            if r and r["user_id"]:
                nm = self.name_of(r["user_id"]) or (r["username"] or "")
                return self._r("B", "%s（%s…）" % (nm or "未知账号", str(r["user_id"])[:8]),
                               "设备表 dev_map：device_id=%s 绑定的账号" % did[:12],
                               [] if nm else ["账号名称"], "设备")
            return self._r("C", "未登记设备 %s…" % did[:10],
                           "日志带 DeviceId 但 dev_map 无记录（新设备/已下线）",
                           ["该设备的账号归属（手工核对或等下次 /Devices 同步）"], "设备")

        if a.startswith("i:L"):
            ua = ",".join(sorted(ua_names))[:40] or "无 UA"
            return self._r("C", "反代聚合桶（%s）" % ua,
                           "IP 被反代改写成回环/本机，只能按播放器+版本聚合；"
                           "多条线路共用时会并成一条。需让反代透传 X-Real-IP",
                           ["真实 IP"], "反代")

        if a.startswith("i:"):
            h = a[2:].split("|")[0]
            cands = []
            # 指纹口径是 sha1("<ip>|<播放器名>")[:12]。已知 IP 集合来自会话快照，
            # 已知播放器名来自本 actor 自己那几行，穷举两者即可反解；
            # 命中的 IP 必须唯一，否则只能算 C。
            for nm in (ua_names or {""}):
                for ip in self.ips:
                    raw = "%s|%s" % (ip, nm or "?")
                    if hashlib.sha1(raw.encode()).hexdigest()[:12] == h:
                        cands.append(ip)
            cands = sorted(set(cands))
            if len(cands) == 1:
                ip = cands[0]
                us = self.ip2uids.get(ip) or set()
                if len(us) == 1:
                    uid = list(us)[0]
                    return self._r("B", "%s（%s…）" % (self.name_of(uid) or "未知账号", uid[:8]),
                                   "指纹反解唯一命中 IP %s，该 IP 在设备表只对应一个账号" % ip,
                                   [], "IP")
                return self._r("C", "IP %s（%d 个账号共用）" % (ip, len(us) or 1),
                               "指纹反解唯一命中 IP，但该出口对应多个账号，不能定人",
                               ["uid（该出口上谁在用）"] if not us else ["uid"],
                               "IP")
            if len(cands) > 1:
                return self._r("C", "多个候选 IP（%d）" % len(cands),
                               "同 IP+播放器组合的指纹碰撞，或该播放器名在多条线路出现",
                               ["uid", "真实 IP"], "IP")
            return self._r("D", "仅有 IP 指纹 %s" % h,
                           "IP 不在会话快照/设备表，无法反解",
                           ["uid", "真实 IP", "该出口的设备清单"], "IP")

        if a.startswith("s:"):
            return self._r("A", {"panel": "面板/脚本", "local": "本机回环",
                                 "bot": "脚本 UA"}.get(a[2:], a), "系统流量，非用户",
                           [], "系统")
        return self._r("D", "无法归因", "既无 uid 也无 IP/设备", ["uid", "IP", "DeviceId"], "未知")

    @staticmethod
    def _r(lv, who, ev, missing, kind):
        return {"lv": lv, "who": who, "ev": ev, "missing": missing, "kind": kind}


def _window(conn, args):
    if args.frm and args.to:
        return args.frm, args.to
    row = conn.execute("SELECT MIN(minute), MAX(minute) FROM req_min").fetchone()
    if not row or not row[1]:
        raise Fail("req_min 里没有数据", 2)
    end = dt.datetime.strptime(str(row[1])[:16], TS_FMT)
    if args.to:
        end = dt.datetime.strptime(args.to[:16], TS_FMT)
    start = end - dt.timedelta(hours=args.hours)
    if args.frm:
        start = dt.datetime.strptime(args.frm[:16], TS_FMT)
    return start.strftime(TS_FMT), end.strftime(TS_FMT)


def _load_users(path):
    if not path:
        return {}
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    out = {}
    for u in data or []:
        uid = u.get("Id") or u.get("id") or ""
        nm = u.get("Name") or u.get("name") or ""
        if uid:
            out[str(uid)] = nm
    return out


def cmd_audit(args):
    users = _load_users(args.users)
    conn = open_db(args.db, ro=not args.apply)
    try:
        if "uid" not in table_cols(conn, "req_min"):
            log("提示：req_min 无 uid 列，本次按 actor 推断（建议先 migrate/backfill）")
        frm, to = _window(conn, args)
        rows = conn.execute(
            "SELECT minute,actor,ua,ver,cls,cnt,ms_sum,ms_max,slow_cnt,err_cnt,un,isrc,uid "
            "FROM req_min WHERE minute >= ? AND minute <= ?", (frm, to)).fetchall()
        if not rows:
            raise Fail("窗口 %s ~ %s 内没有数据" % (frm, to), 2)

        agg = {}
        for r in rows:
            act = str(r["actor"] or "x:none")
            d = agg.get(act)
            if not d:
                d = agg[act] = {"actor": act, "cnt": 0, "err": 0, "slow": 0, "ms": 0,
                                "mx": 0, "ua": set(), "ver": set(), "un": set(),
                                "uid": set(), "cls": {}, "first": r["minute"],
                                "last": r["minute"], "mins": set(), "isrc": set()}
            c = int(r["cnt"] or 0)
            d["cnt"] += c
            d["err"] += int(r["err_cnt"] or 0)
            d["slow"] += int(r["slow_cnt"] or 0)
            d["ms"] += int(r["ms_sum"] or 0)
            d["mx"] = max(d["mx"], int(r["ms_max"] or 0))
            if r["ua"] and r["ua"] != "未知":
                d["ua"].add(str(r["ua"]))
            if r["ver"]:
                d["ver"].add(str(r["ver"]))
            if r["un"]:
                d["un"].add(str(r["un"]))
            if r["uid"]:
                d["uid"].add(str(r["uid"]))
            if r["isrc"]:
                d["isrc"].add(str(r["isrc"]))
            cls = str(r["cls"] or "其他")
            d["cls"][cls] = d["cls"].get(cls, 0) + c
            d["mins"].add(str(r["minute"]))
            d["first"] = min(d["first"], r["minute"])
            d["last"] = max(d["last"], r["minute"])

        # 字段缺口：明细表里 5xx/慢请求缺 uid 的比例，是最该先补的
        evt_gap = {}
        if has_table(conn, "req_evt"):
            for r in conn.execute(
                    "SELECT COUNT(*) n, SUM(CASE WHEN uid IS NULL OR uid='' THEN 1 ELSE 0 END) g, "
                    "SUM(CASE WHEN ua IN ('','未知') THEN 1 ELSE 0 END) u "
                    "FROM req_evt WHERE minute >= ? AND minute <= ?", (frm, to)):
                evt_gap = {"n": int(r["n"] or 0), "gap": int(r["g"] or 0),
                           "ua_gap": int(r["u"] or 0)}

        res = Resolver(conn, users)
        out = []
        for act, d in agg.items():
            rr = res.resolve(act, d["ua"] or {""}, d["ver"] or {""})
            # 库里已经有 uid 列时，以列为准（它是入库时算出来的，比事后反解可靠）
            if d["uid"]:
                uids = sorted(d["uid"])
                nm = [res.name_of(u) for u in uids]
                src = ("（回填来源 %s）" % ",".join(sorted(d["isrc"]))) if d["isrc"] else ""
                if len(uids) == 1 and nm[0]:
                    rr = {"lv": "A", "who": "%s（%s…）" % (nm[0], uids[0][:8]),
                          "ev": "req_min.uid 直取" + src, "missing": [], "kind": "账号"}
                elif len(uids) == 1:
                    rr = {"lv": "A", "who": "未知账号（%s…）" % uids[0][:8],
                          "ev": "req_min.uid 直取" + src + "，用户表无此 ID",
                          "missing": ["账号名称"], "kind": "账号"}
                else:
                    rr = {"lv": "C", "who": "同一 actor 混有 %d 个 uid" % len(uids),
                          "ev": "req_min.uid 多值：%s" % ",".join(u[:8] for u in uids[:3]),
                          "missing": ["稳定 uid（核对是否共用设备/出口）"], "kind": "账号"}
            if not d["ua"]:
                rr["missing"] = sorted(set(rr["missing"]) | {"UserAgent"})
            # 缺口只报「这一行真正缺、且缺了会影响判断」的字段：
            # 已经反解出账号的 IP 行，不必再要求 uid。
            if rr["kind"] in ("IP", "反代"):
                add = {"真实 IP"}
                if rr["lv"] != "B":
                    add.add("uid")
                rr["missing"] = sorted(set(rr["missing"]) | add)
            out.append({
                "actor": act, "cnt": d["cnt"], "err": d["err"], "slow": d["slow"],
                "avg": (d["ms"] / d["cnt"]) if d["cnt"] else 0.0,
                "mx": d["mx"], "ua": ",".join(sorted(d["ua"]))[:60],
                "ver": ",".join(sorted(d["ver"]))[:24],
                "un": ",".join(sorted(d["un"]))[:40],
                "isrc": ",".join(sorted(d["isrc"]))[:16],
                "cls": sorted(d["cls"].items(), key=lambda x: -x[1])[:3],
                "first": str(d["first"])[:16], "last": str(d["last"])[:16],
                "mins": len(d["mins"]),
                "per_min": d["cnt"] / max(1, len(d["mins"])),
                "lv": rr["lv"], "who": rr["who"], "ev": rr["ev"],
                "missing": rr["missing"], "kind": rr["kind"],
            })
        out.sort(key=lambda x: -x["cnt"])
        for i, r in enumerate(out, 1):
            r["rank"] = i

        _print_audit(out, frm, to, evt_gap, args.top)
        if args.json:
            atomic_write(args.json, json.dumps(
                {"window": [frm, to], "evt_gap": evt_gap, "rows": out},
                ensure_ascii=False, indent=2))
            log("JSON 已写入 %s" % args.json)
        if args.html:
            atomic_write(args.html, _html_audit(out, frm, to, evt_gap))
            log("HTML 已写入 %s" % args.html)
        return 0
    finally:
        conn.close()


def _print_audit(rows, frm, to, evt_gap, top):
    print("=== 归因审计 %s ~ %s ===" % (frm, to))
    print("actor %d 个 · 请求 %d 次 · 5xx %d · 慢请求 %d"
          % (len(rows), sum(r["cnt"] for r in rows),
             sum(r["err"] for r in rows), sum(r["slow"] for r in rows)))
    lv = {}
    for r in rows:
        lv[r["lv"]] = lv.get(r["lv"], 0) + 1
    print("置信度分布：" + " · ".join("%s %d" % (LEVEL[k], lv.get(k, 0))
                                 for k in "ABCD" if lv.get(k)))
    if evt_gap.get("n"):
        print("异常明细 %d 条，其中缺 uid %d（%.1f%%）、缺 UA %d（%.1f%%）"
              % (evt_gap["n"], evt_gap["gap"],
                 evt_gap["gap"] * 100.0 / evt_gap["n"],
                 evt_gap["ua_gap"], evt_gap["ua_gap"] * 100.0 / evt_gap["n"]))
    print()
    print("%-3s %-34s %6s %5s %5s  %-4s %-26s %s"
          % ("#", "actor", "请求", "5xx", "慢", "置信", "身份判断", "需进一步核查"))
    for r in rows[:top]:
        print("%-3d %-34s %6d %5d %5d  %-4s %-26s %s"
              % (r["rank"], r["actor"][:34], r["cnt"], r["err"], r["slow"],
                 r["lv"], r["who"][:26], ",".join(r["missing"]) or "-"))
    if len(rows) > top:
        print("… 其余 %d 条用 --top 或 --json/--html 查看" % (len(rows) - top))


# ---------------------------------------------------------------- 6. HTML

_CSS = """
:root{--bg:#f6f7f9;--card:#fff;--fg:#1b2330;--mut:#66707d;--line:#e3e7ed;
--a:#1a7f37;--b:#1f6feb;--c:#b26a00;--d:#b42318;--chip:#f0f3f7}
@media (prefers-color-scheme:dark){:root{--bg:#0f141b;--card:#161d26;--fg:#e6ebf2;
--mut:#9aa6b4;--line:#26303c;--chip:#1d2732;--a:#4ac26b;--b:#6cb6ff;--c:#e3b341;--d:#ff7b72}}
*{box-sizing:border-box}
body{margin:0;padding:28px;background:var(--bg);color:var(--fg);
font:14px/1.6 -apple-system,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:26px 0 10px}
.sub{color:var(--mut);font-size:13px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:16px 18px;margin:14px 0}
.kpi{display:flex;gap:26px;flex-wrap:wrap}
.kpi div b{display:block;font-size:19px}
.kpi div span{color:var(--mut);font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left;
vertical-align:top}
th{color:var(--mut);font-weight:600;position:sticky;top:0;background:var(--card);
white-space:nowrap}
td.n{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
td:last-child{min-width:170px;max-width:280px}
tr:nth-child(even) td{background:color-mix(in srgb,var(--chip) 45%,transparent)}
.chip{display:inline-block;padding:1px 7px;border-radius:999px;background:var(--chip);
font-size:12px}
.A{color:var(--a)}.B{color:var(--b)}.C{color:var(--c)}.D{color:var(--d)}
.mut{color:var(--mut)}code{font-size:12px}
.wrap{overflow:auto;max-height:70vh;border:1px solid var(--line);border-radius:10px}
"""


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _html_audit(rows, frm, to, evt_gap):
    tot = sum(r["cnt"] for r in rows) or 1
    lv = {}
    for r in rows:
        lv[r["lv"]] = lv.get(r["lv"], 0) + 1
    tr = []
    for r in rows:
        tr.append(
            "<tr><td class='n'>%d</td><td><code>%s</code><div class='mut'>%s</div></td>"
            "<td class='n'>%d<div class='mut'>%.1f/min</div></td>"
            "<td class='n'>%d</td><td class='n'>%d</td><td class='n'>%.0f</td>"
            "<td><span class='chip %s'>%s</span></td><td>%s<div class='mut'>%s</div></td>"
            "<td class='mut'>%s</td><td>%s</td></tr>" % (
                r["rank"], _esc(r["actor"]), _esc(r["kind"]), r["cnt"], r["per_min"],
                r["err"], r["slow"], r["avg"], r["lv"], r["lv"], _esc(r["who"]),
                _esc(r["ev"]), _esc(r["ua"] or "无 UA"), _esc(",".join(r["missing"]) or "—")))
    gap = ""
    if evt_gap.get("n"):
        gap = ("<div class='card'><h2 style='margin-top:0'>异常明细字段缺口</h2>"
               "<div class='kpi'><div><b>%d</b><span>明细条数</span></div>"
               "<div><b>%d（%.1f%%）</b><span>缺 uid</span></div>"
               "<div><b>%d（%.1f%%）</b><span>缺 UA</span></div></div>"
               "<p class='mut'>这两项是「只有 IP 的条目」的根因：明细表在 401/404 "
               "这类失败上常常拿不到请求头。补齐后嫌疑榜可再降一档。</p></div>"
               % (evt_gap["n"], evt_gap["gap"], evt_gap["gap"] * 100.0 / evt_gap["n"],
                  evt_gap["ua_gap"], evt_gap["ua_gap"] * 100.0 / evt_gap["n"]))
    return """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>归因审计 %s ~ %s</title><style>%s</style>
<h1>访问日志归因审计</h1>
<div class="sub">窗口 %s ~ %s · 共 %d 个 actor · %d 次请求</div>
<div class="card"><div class="kpi">
<div><b>%d</b><span>A 直接命中</span></div>
<div><b>%d</b><span>B 唯一反解</span></div>
<div><b>%d</b><span>C 推断</span></div>
<div><b>%d</b><span>D 无法确认</span></div>
</div><p class="mut">A/B 可直接当作事实使用；C 只能用于「同一条线路/同一台设备」的
观察，不能据以下结论；D 需要补字段后重跑。置信度由确定性的推导规则给出，
不含人工猜测。</p></div>
%s
<div class="wrap"><table><thead><tr><th>#</th><th>actor</th><th>请求</th>
<th>5xx</th><th>慢</th><th>均耗时ms</th><th>置信</th><th>身份判断</th>
<th>播放器</th><th>需进一步核查</th></tr></thead><tbody>%s</tbody></table></div>
<p class="mut" style="margin-top:18px">生成：attrfix.py audit · 数据源 req_min/req_evt</p>
</html>""" % (_esc(frm), _esc(to), _CSS, _esc(frm), _esc(to), len(rows), tot,
             lv.get("A", 0), lv.get("B", 0), lv.get("C", 0), lv.get("D", 0),
             gap, "".join(tr))


# ---------------------------------------------------------------- 7. CLI

def build_parser():
    p = argparse.ArgumentParser(
        prog="attrfix",
        description="Emby 访问日志归因埋点修复 / 历史补全 / 逐条审计",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  attrfix.py selftest\n"
               "  attrfix.py replay /var/log/embyserver.txt --top 20\n"
               "  attrfix.py migrate --db /opt/panel/data.db --apply\n"
               "  attrfix.py backfill --db /opt/panel/data.db --apply\n"
               "  attrfix.py audit --db /opt/panel/data.db --hours 24 --html a.html\n")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("selftest", help="内置用例自检（不访问数据库）")
    s.set_defaults(func=cmd_selftest)

    s = sub.add_parser("replay", help="离线回放日志，验证 uid/孤儿响应覆盖率")
    s.add_argument("file")
    s.add_argument("--top", type=int, default=20)
    s.add_argument("--max-mb", type=float, default=0, help="只读末尾 N MB，0 表示全读")
    s.add_argument("--json", default="")
    s.set_defaults(func=cmd_replay)

    s = sub.add_parser("migrate", help="给 req_min/req_evt 补 uid 列与索引（幂等）")
    s.add_argument("--db", default=os.getenv("REQ_DB", ""))
    s.add_argument("--apply", action="store_true")
    s.add_argument("--check", action="store_true", help="等同不加 --apply")
    s.set_defaults(func=cmd_migrate)

    s = sub.add_parser("backfill", help="用确定性规则回填历史行的 uid")
    s.add_argument("--db", default=os.getenv("REQ_DB", ""))
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_backfill)

    s = sub.add_parser("audit", help="按 actor 输出身份判断、证据、置信度与缺口")
    s.add_argument("--db", default=os.getenv("REQ_DB", ""))
    s.add_argument("--hours", type=int, default=24)
    s.add_argument("--from", dest="frm", default="")
    s.add_argument("--to", default="")
    s.add_argument("--top", type=int, default=40)
    s.add_argument("--users", default="", help="Emby /Users 的 JSON 导出，用于补全账号名")
    s.add_argument("--json", default="")
    s.add_argument("--html", default="")
    s.add_argument("--apply", action="store_true", help="允许写库（默认只读打开）")
    s.set_defaults(func=cmd_audit)
    return p


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    if not getattr(a, "func", None):
        p.print_help()
        return 1
    try:
        return a.func(a) or 0
    except Fail as e:
        sys.stderr.write("错误：%s\n" % e)
        return e.code
    except sqlite3.Error as e:
        sys.stderr.write("数据库错误：%s\n" % e)
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("已中断\n")
        return 130


if __name__ == "__main__":
    sys.exit(main())
