"""静态资源版本号：按文件内容生成短哈希，避免改样式后浏览器仍用旧缓存。

之前 CSS 用 ?v=1 手工版本号，修改 layout_v3.css 内容后忘了递增版本号，
而 /static 带 24 小时强缓存，导致新模板配旧样式（例如用户配置弹窗版式错乱）。
改为由文件内容哈希自动生成版本串，模板里写 asset_v('css/xxx.css') 即可。
"""
import hashlib
from functools import lru_cache
from pathlib import Path

_STATIC_DIR = Path(__file__).resolve().parents[2] / "static"


@lru_cache(maxsize=128)
def _content_hash(path_str: str, mtime_ns: int, size: int) -> str:
    try:
        data = Path(path_str).read_bytes()
    except OSError:
        return "1"
    return hashlib.md5(data).hexdigest()[:8]


def asset_v(rel: str) -> str:
    """返回 static 下某个文件的 8 位内容哈希；文件不存在时回退 "1"。"""
    rel = (rel or "").lstrip("/")
    if rel.startswith("static/"):
        rel = rel[len("static/"):]
    p = _STATIC_DIR / rel
    try:
        st = p.stat()
    except OSError:
        return "1"
    return _content_hash(str(p), st.st_mtime_ns, st.st_size)
