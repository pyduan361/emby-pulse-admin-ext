"""页面内联脚本块作用域中间件
--------------------------------------------------------------------------
背景：模板里的 <script> 都在全局作用域执行。首次整页加载时，页面脚本顶层的
const / let 会进入全局词法环境；之后站内软导航（static/js/soft-nav.js）把
新页面的内联脚本包进块作用域执行时，新页面里同名的 `function foo()` 会按
Annex B 提升为全局 var，与已存在的全局词法绑定冲突，直接抛
`SyntaxError: Identifier 'foo' has already been declared` 导致整段脚本不执行
（例如 「esc」）。

这里在服务端渲染完成后，把「主内容区 <main>」和「block scripts 区域」里的
内联脚本统一包进 { ... } 块作用域，与软导航重复进入页面时的执行方式保持一致：
- let / const / class 留在块内，离开页面即回收，不再泄漏到全局词法环境；
- 非严格模式下块内 function 声明仍会按 Annex B 挂到 window（onclick="fn()"
  这类内联事件照常可用）；
- 带 src 的外链脚本、type="module" / application/json 等自带作用域或非脚本
  类型保持原样。

只对布局页（带 ep-scripts 标记）生效，独立页（myfreq / login / register）不动。
"""
import re

_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script\s*>", re.S | re.I)
_MAIN_RE = re.compile(r"<main\b[^>]*>.*?</main\s*>", re.S | re.I)
_TYPE_RE = re.compile(r"type\s*=\s*[\"']?([^\"'\s>]+)", re.I)
_BEGIN = "<!--ep-scripts-begin-->"
_END = "<!--ep-scripts-end-->"
_JS_TYPES = ("", "text/javascript", "application/javascript", "application/ecmascript", "text/ecmascript")
# 顶层函数声明（含 async / generator）。块作用域下只有普通 function 能按 Annex B
# 挂到全局，async function 始终是块内绑定：内联事件 onsubmit="doSubmit(event)"
# 这类调用会直接 ReferenceError（2026-12-29 求片页提交被原生提交刷新即此因）。
_FUNC_DECL_RE = re.compile(
    r"^[ \t]*(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\(", re.M)


def _expose_footer(code: str) -> str:
    """把块内声明的函数挂回 window，供模板里的内联事件属性调用。"""
    names = []
    for n in _FUNC_DECL_RE.findall(code):
        if n not in names:
            names.append(n)
    if not names:
        return ""
    lines = ["", ";void function(){"]
    for n in names:
        lines.append(
            "  try{ if (typeof %s === 'function') window[%r] = %s; }catch(e){}" % (n, n, n))
    lines.append("}();")
    return "\n".join(lines)


def _wrap_region(region: str) -> str:
    def repl(m):
        attrs, code = m.group(1), m.group(2)
        if re.search(r"\bsrc\s*=", attrs, re.I):
            return m.group(0)
        tm = _TYPE_RE.search(attrs)
        if tm and tm.group(1).strip().lower() not in _JS_TYPES:
            return m.group(0)
        if not code.strip():
            return m.group(0)
        return "<script%s>{\n%s%s\n}</script>" % (attrs, code, _expose_footer(code))

    return _SCRIPT_RE.sub(repl, region)


def wrap_page_scripts(html: str) -> str:
    """只处理布局页：block scripts 区域 + 主内容区。幂等性不保证（重复调用会套两层，
    嵌套块在语法上仍然合法）。"""
    if _BEGIN not in html or _END not in html:
        return html

    # 1) block scripts 区域
    out = []
    pos = 0
    while True:
        b = html.find(_BEGIN, pos)
        if b < 0:
            out.append(html[pos:])
            break
        e = html.find(_END, b)
        if e < 0:
            out.append(html[pos:])
            break
        out.append(html[pos:b + len(_BEGIN)])
        out.append(_wrap_region(html[b + len(_BEGIN):e]))
        out.append(_END)
        pos = e + len(_END)
    html = "".join(out)

    # 2) 主内容区（仅第一个 <main ...>...</main>）
    m = _MAIN_RE.search(html)
    if m:
        html = html[:m.start()] + _wrap_region(m.group(0)) + html[m.end():]

    return html


class PageScriptScopeMiddleware:
    """纯 ASGI 中间件：只改写 text/html 响应体，其余请求/响应原样透传。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method") not in ("GET", "HEAD"):
            return await self.app(scope, receive, send)

        state = {"html": False, "start": None}
        buf = []

        async def send_wrapper(message):
            mtype = message.get("type")
            if mtype == "http.response.start":
                headers = message.get("headers") or []
                ctype = b""
                for k, v in headers:
                    if k.lower() == b"content-type":
                        ctype = v.lower()
                        break
                if b"text/html" in ctype:
                    state["html"] = True
                    state["start"] = message
                    return
                await send(message)
                return
            if mtype == "http.response.body":
                if not state["html"]:
                    await send(message)
                    return
                buf.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                raw = b"".join(buf)
                text = raw.decode("utf-8", "replace")
                new_text = wrap_page_scripts(text)
                data = new_text.encode("utf-8")
                start = dict(state["start"])
                out_headers = []
                for k, v in (start.get("headers") or []):
                    if k.lower() == b"content-length":
                        continue
                    out_headers.append((k, v))
                out_headers.append((b"content-length", str(len(data)).encode("latin-1")))
                start["headers"] = out_headers
                await send(start)
                await send({"type": "http.response.body", "body": data, "more_body": False})
                return
            await send(message)

        await self.app(scope, receive, send_wrapper)
