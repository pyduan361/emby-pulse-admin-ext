# -*- coding: utf-8 -*-
"""只在会话内容真正变化时才回写 cookie 的 SessionMiddleware。

背景：Starlette 自带的 SessionMiddleware 只要请求里带着一份合法的 session
cookie，就会无条件在响应上重新签发 Set-Cookie（哪怕接口只是只读查询或静态
资源）。用户点退出登录时，退出前页面已经发出的轮询请求（通知 30s、直播 10s、
图片代理等）如果在 /logout 之后才返回，就会把刚被清掉的旧会话 cookie 又写回
浏览器；刷新登录页看到合法会话就又被送回后台，表现为“退出后刷新自动登录”。

这里在 Starlette 0.41 实现的基础上只加一件事：记录请求开始时的会话快照，
响应时对比当前会话；内容没变就不下发 Set-Cookie（原本就没有 cookie 也不发）。
登录、改资料等真正写入会话的请求照常签发/清空 cookie，行为与原来一致。
"""
import json
from base64 import b64decode, b64encode
from typing import Optional

from itsdangerous import BadSignature, TimestampSigner
from starlette.datastructures import MutableHeaders
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def _snapshot(session) -> str:
    """把会话内容序列化成可比较的字符串；序列化失败则不复用（按已变化处理）。"""
    try:
        return json.dumps(session, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        return ""


class SessionMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        secret_key: str,
        session_cookie: str = "session",
        max_age: Optional[int] = 14 * 24 * 60 * 60,
        path: str = "/",
        same_site: str = "lax",
        https_only: bool = False,
        domain: Optional[str] = None,
    ) -> None:
        self.app = app
        self.signer = TimestampSigner(str(secret_key))
        self.session_cookie = session_cookie
        self.max_age = max_age
        self.path = path
        self.security_flags = "httponly; samesite=" + same_site
        if https_only:
            self.security_flags += "; secure"
        if domain is not None:
            self.security_flags += f"; domain={domain}"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):  # pragma: no cover
            await self.app(scope, receive, send)
            return

        connection = HTTPConnection(scope)
        initial_session_was_empty = True

        if self.session_cookie in connection.cookies:
            data = connection.cookies[self.session_cookie].encode("utf-8")
            try:
                data = self.signer.unsign(data, max_age=self.max_age)
                scope["session"] = json.loads(b64decode(data))
                initial_session_was_empty = False
            except BadSignature:
                scope["session"] = {}
        else:
            scope["session"] = {}

        initial_snapshot = _snapshot(scope["session"])

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                current = scope.get("session") or {}
                changed = _snapshot(current) != initial_snapshot
                if current:
                    if changed:
                        # 会话内容有更新（登录、改资料等）：照常签发新 cookie
                        data = b64encode(
                            json.dumps(current).encode("utf-8")
                        )
                        data = self.signer.sign(data)
                        headers = MutableHeaders(scope=message)
                        header_value = (
                            "{session_cookie}={data}; path={path}; {max_age}"
                            "{security_flags}".format(
                                session_cookie=self.session_cookie,
                                data=data.decode("utf-8"),
                                path=self.path,
                                max_age=f"Max-Age={self.max_age}; " if self.max_age else "",
                                security_flags=self.security_flags,
                            )
                        )
                        headers.append("Set-Cookie", header_value)
                    # 内容未变（只读请求 / 静态资源）：不下发 Set-Cookie，
                    # 避免退出后在途请求的响应把旧会话 cookie 重新写回浏览器。
                elif not initial_session_was_empty and changed:
                    # 会话被清空（退出登录）：下发过期 cookie 删除它
                    headers = MutableHeaders(scope=message)
                    header_value = (
                        "{session_cookie}={data}; path={path}; {expires}"
                        "{security_flags}".format(
                            session_cookie=self.session_cookie,
                            data="null",
                            path=self.path,
                            expires="expires=Thu, 01 Jan 1970 00:00:00 GMT; ",
                            security_flags=self.security_flags,
                        )
                    )
                    headers.append("Set-Cookie", header_value)
            await send(message)

        await self.app(scope, receive, send_wrapper)
