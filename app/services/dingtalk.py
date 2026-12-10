"""钉钉机器人渠道。

Foam 支持 TG / 钉钉 / 企微三渠道，这套面板之前只有后两者。补一个钉钉，
用在「入库通知」上：想同时推到钉钉群，就在入库渠道里勾上 dingtalk。

只支持自定义机器人 webhook（群设置 → 智能群助手 → 添加机器人 → 自定义），
可选「加签」。不加签就把 secret 留空。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import time
import urllib.parse

import requests

from app.core.config import cfg


def enabled() -> bool:
    return bool(cfg.get("dingtalk_enable")) and bool((cfg.get("dingtalk_webhook") or "").strip())


def _signed_url() -> str:
    url = (cfg.get("dingtalk_webhook") or "").strip()
    secret = (cfg.get("dingtalk_secret") or "").strip()
    if not secret:
        return url
    ts = str(round(time.time() * 1000))
    string_to_sign = f"{ts}\n{secret}"
    digest = hmac.new(secret.encode("utf-8"), string_to_sign.encode("utf-8"),
                      digestmod=hashlib.sha256).digest()
    sign = urllib.parse.quote_plus(base64.b64encode(digest))
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timestamp={ts}&sign={sign}"


_TAG_RE = re.compile(r"<[^>]+>")


def to_plain(text: str) -> str:
    """把发给 TG 的 HTML 文案压成钉钉能看的纯文本。

    钉钉 markdown 只认 `###`、`**`、`>` 和链接，<b> 会被原样打出来，
    所以这里先剥标签、解码实体，再把 - 列表保留下来。
    """
    s = str(text or "")
    s = s.replace("<br>", "\n").replace("<br/>", "\n").replace("<br />", "\n")
    s = _TAG_RE.sub("", s)
    s = html.unescape(s)
    # 连续空行压成一行，钉钉里空行太宽
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def send(title: str, text: str, timeout: int = 8) -> dict:
    """发一条 markdown 消息。返回 {ok, message}。"""
    if not enabled():
        return {"ok": False, "message": "钉钉渠道未开启或没配 webhook"}
    body_text = to_plain(text)
    if len(body_text) > 18000:
        body_text = body_text[:18000] + "\n\n…（内容过长已截断）"
    payload = {
        "msgtype": "markdown",
        "markdown": {"title": (title or "茉莉Emby")[:64], "text": body_text or "-"},
    }
    try:
        res = requests.post(_signed_url(), json=payload, timeout=timeout)
        data = res.json() if res.content else {}
        if int(data.get("errcode", -1)) == 0:
            return {"ok": True, "message": "ok"}
        return {"ok": False, "message": f"{data.get('errcode')}: {data.get('errmsg')}"}
    except Exception as e:
        return {"ok": False, "message": str(e)}
