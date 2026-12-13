# -*- coding: utf-8 -*-
"""只压文本响应（JSON / HTML / CSS / JS / SVG），图片、视频、CSV 原样透传。

为什么不用 Starlette 自带的 GZipMiddleware：它不看 Content-Type，海报图（JPEG）
也会被 zlib level 9 压一遍 —— CPU 白烧、体积只小 1~2%，一屏 20 张图就是几百毫秒。
"""
import zlib

TEXT_TYPES = (
    "application/json",
    "application/javascript",
    "application/xml",
    "application/xhtml+xml",
    "text/html",
    "text/plain",
    "text/css",
    "text/javascript",
    "text/xml",
    "image/svg+xml",
)


class TextGZipMiddleware:
    def __init__(self, app, minimum_size=1024, level=6):
        self.app = app
        self.minimum_size = minimum_size
        self.level = level

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        req_headers = dict(scope["headers"])
        if b"gzip" not in req_headers.get(b"accept-encoding", b"").lower():
            return await self.app(scope, receive, send)

        state = {"gzip": False, "z": None}

        async def send_wrapper(message):
            mtype = message["type"]

            if mtype == "http.response.start":
                status = message["status"]
                hdrs = dict(message["headers"])
                ctype = (hdrs.get(b"content-type") or b"").decode("latin-1").lower()
                clen = hdrs.get(b"content-length")
                try:
                    small = clen is not None and int(clen) < self.minimum_size
                except (TypeError, ValueError):
                    small = False

                if (
                    status < 200
                    or status in (204, 206, 304)
                    or b"content-encoding" in hdrs
                    or b"content-range" in hdrs
                    or not ctype.startswith(TEXT_TYPES)
                    or small
                ):
                    state["gzip"] = False
                    return await send(message)

                state["gzip"] = True
                state["z"] = zlib.compressobj(self.level, zlib.DEFLATED, 31)
                new_headers = [(k, v) for k, v in message["headers"] if k.lower() != b"content-length"]
                new_headers.append((b"content-encoding", b"gzip"))
                if b"vary" not in hdrs:
                    new_headers.append((b"vary", b"Accept-Encoding"))
                return await send({"type": "http.response.start", "status": status, "headers": new_headers})

            if mtype == "http.response.body":
                if not state["gzip"]:
                    return await send(message)
                body = message.get("body", b"")
                more_body = message.get("more_body", False)
                out = state["z"].compress(body) if body else b""
                if not more_body:
                    out += state["z"].flush()
                    state["gzip"] = False
                    state["z"] = None
                return await send({"type": "http.response.body", "body": out, "more_body": more_body})

            return await send(message)

        await self.app(scope, receive, send_wrapper)
