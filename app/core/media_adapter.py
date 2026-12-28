import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from app.core.config import cfg
import logging

logger = logging.getLogger("uvicorn")

class MediaServerAdapter:
    def __init__(self, host_getter=None, key_getter=None):
        # 🔥 工业级抗压处理：使用全局 Session 复用连接，并设置指数退避重试
        self.session = requests.Session()
        # 连接错误 / 5xx 各重试 1 次即可：urllib3 默认连读超时也会重试 3 次，
        # 上游一拥堵（常规台 /Users 40~60s、/Sessions 10s）就把一次 6s 超时放大成
        # 4×6=24s，整站页面跟着一起卡。这里显式关掉读超时重试（read=0）。
        retries = Retry(total=2, connect=1, read=0, backoff_factor=0.3,
                        status_forcelist=[500, 502, 503, 504])
        self.session.mount('http://', HTTPAdapter(max_retries=retries, pool_connections=100, pool_maxsize=100))
        self.session.mount('https://', HTTPAdapter(max_retries=retries, pool_connections=100, pool_maxsize=100))
        # 多 Emby 支持：可传入动态读取 host/key 的 getter（不传则读默认常规配置）
        self._host_getter = host_getter
        self._key_getter = key_getter

    @property
    def host(self):
        if self._host_getter is not None:
            return (self._host_getter() or "").rstrip('/')
        return cfg.get("emby_host", "").rstrip('/')

    @property
    def api_key(self):
        if self._key_getter is not None:
            return self._key_getter() or ""
        return cfg.get("emby_api_key", "")

    @property
    def server_type(self):
        # 获取类型，转为小写，默认为 emby
        return cfg.get("server_type", "emby").lower()

    def _build_url(self, path: str) -> str:
        """智能路由转换器：解决 Jellyfin 和 Emby 路径差异"""
        if not path.startswith('/'):
            path = '/' + path
        
        if self.server_type == "jellyfin":
            # Jellyfin 的 API 抛弃了 /emby 前缀
            if path.startswith('/emby/'):
                path = path.replace('/emby/', '/', 1)
        else:
            # Emby 保留 /emby 前缀
            if not path.startswith('/emby/'):
                path = '/emby' + path

        return f"{self.host}{path}"

    def _get_headers(self, custom_headers=None) -> dict:
        """智能鉴权转换器：解决鉴权方式差异"""
        headers = {}
        if self.server_type == "jellyfin":
            headers["Authorization"] = f'MediaBrowser Token="{self.api_key}"'
        else:
            headers["X-Emby-Token"] = self.api_key
        
        if custom_headers:
            headers.update(custom_headers)
        return headers

    def request(self, method: str, path: str, **kwargs):
        """统一请求拦截入口"""
        if not self.host or not self.api_key:
            raise ValueError("Media Server 尚未配置完整 (Host 或 API Key 缺失)")

        url = self._build_url(path)
        kwargs['headers'] = self._get_headers(kwargs.get('headers'))
        
        # 因为已经统一使用了 Header 鉴权，所以清理掉可能存在的 URL Params 里的 api_key (更安全优雅)
        if 'params' in kwargs and kwargs['params'] and 'api_key' in kwargs['params']:
            del kwargs['params']['api_key']

        return self.session.request(method, url, **kwargs)

    # 便捷方法包装
    def get(self, path: str, **kwargs): return self.request('GET', path, **kwargs)
    def post(self, path: str, **kwargs): return self.request('POST', path, **kwargs)
    def delete(self, path: str, **kwargs): return self.request('DELETE', path, **kwargs)

# 实例化单例，全局复用
media_api = MediaServerAdapter()
# 追新 Emby 适配器（动态读取 emby2_host / emby2_api_key；未配置时调用会抛 ValueError）
media_api2 = MediaServerAdapter(
    host_getter=lambda: (cfg.get("emby2_host", "") or ""),
    key_getter=lambda: (cfg.get("emby2_api_key", "") or ""),
)