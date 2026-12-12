#!/usr/bin/env python3
"""Emby 访问日志采集器：实时统计 HTTP 请求频率，聚合后上报给面板。

跑在面板所在服务器（us-8-8），通过 SSH 读取 Emby 机器的
/data/emby-config/logs/embyserver.txt（tail -F 跟随，自动处理日志轮转）。

只做计数，不落原始日志：每 10 秒把 {分钟, UserAgent, 请求类型} 的计数
POST 到面板 /api/reqfreq/ingest。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

CONFIG = "/opt/ep-ext-new/config/config.json"
PANEL = "http://127.0.0.1:10309/api/reqfreq/ingest"
SSH_HOST = os.getenv("EMBY_SSH_HOST", "root@103.236.99.177")
SSH_PORT = os.getenv("EMBY_SSH_PORT", "55510")
# 密码走环境变量（systemd EnvironmentFile），不要写进仓库
SSH_PASS = os.getenv("EMBY_SSH_PASS", "")
LOG = "/data/emby-config/logs/embyserver.txt"
STATE = "/opt/req-collector/state.json"
BACKFILL = 30000          # 首次回溯行数（约 3 小时）
FLUSH_SEC = 10
RESUME_GAP = 1800         # 断点 30 分钟内重启就接着采集，不回溯（避免重复计数）

REQ = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}):\d{2}\.\d+ \w+ .*?http/1\.1 "
    r"(GET|POST|PUT|DELETE|HEAD|OPTIONS) (\S+)(?:.*?UserAgent: ([^,\r\n]+))?"
)


def classify(path):
    p = path.lower()
    # /videos|/audio 下都是取流：stream、original、hls 切片、转码进度都算
    if "/videos/" in p or "/audio/" in p:
        return "拉流"
    if "/sessions/playing" in p:
        return "进度上报"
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


def norm_ua(raw):
    if not raw:
        return "未知"
    ua = urllib.parse.unquote(raw.strip())
    ua = re.sub(r"\s+", " ", ua)
    return ua[:60] if ua else "未知"


def token():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return (json.load(f) or {}).get("req_ingest_token") or ""
    except Exception:
        return ""


def post(tok, rows):
    body = json.dumps({"rows": rows}, ensure_ascii=False).encode()
    req = urllib.request.Request(PANEL, data=body, headers={
        "Content-Type": "application/json", "X-Ingest-Token": tok})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode() or "{}")


def load_state():
    """返回上次采到的分钟；文件损坏或过旧就当没有。"""
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f) or {}
        m = st.get("minute") or ""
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


def stream(backfill):
    cmd = ["sshpass", "-p", SSH_PASS, "ssh",
           "-o", "StrictHostKeyChecking=no",
           "-o", "ServerAliveInterval=15",
           "-o", "ServerAliveCountMax=3",
           "-p", SSH_PORT, SSH_HOST,
           "tail -F -n %d %s" % (backfill, LOG)]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            bufsize=1, text=True, errors="ignore")


def main():
    tok = token()
    if not tok:
        print("没有 req_ingest_token，退出", flush=True)
        return
    last_minute = load_state()
    while True:
        proc = stream(0 if last_minute else BACKFILL)
        buf = {}
        last = time.time()
        try:
            for line in proc.stdout:
                m = REQ.match(line)
                if not m:
                    continue
                minute, _method, path, ua_raw = m.group(1), m.group(2), m.group(3), m.group(4)
                if last_minute and minute < last_minute:
                    continue          # 断点之前的不再计，避免重复累加
                if minute > last_minute:
                    last_minute = minute
                    save_state(minute)
                key = (minute, norm_ua(ua_raw), classify(path))
                buf[key] = buf.get(key, 0) + 1

                now = time.time()
                if now - last < FLUSH_SEC:
                    continue
                rows = [{"m": k[0], "ua": k[1], "cls": k[2], "c": v} for k, v in buf.items()]
                buf.clear()
                last = now
                try:
                    post(tok, rows)
                except Exception as e:
                    print("上报失败 %s" % e, flush=True)
                    # 失败不丢数据，攒着下次一起发
                    for r in rows:
                        k = (r["m"], r["ua"], r["cls"])
                        buf[k] = buf.get(k, 0) + r["c"]
        except Exception as e:
            print("读取中断 %s" % e, flush=True)
        finally:
            try:
                proc.kill()
            except Exception:
                pass
            if buf:
                try:
                    post(tok, [{"m": k[0], "ua": k[1], "cls": k[2], "c": v}
                               for k, v in buf.items()])
                except Exception:
                    pass
        time.sleep(3)


if __name__ == "__main__":
    main()
