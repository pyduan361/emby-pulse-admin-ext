from fastapi import APIRouter, Response
from app.core.config import cfg, DB_PATH
import os
from concurrent.futures import ThreadPoolExecutor
from app.core.media_adapter import media_api  # 🔥 引入核心适配器
import requests
import threading
import time
import urllib.parse
import logging
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import re

# 初始化日志
logger = logging.getLogger("uvicorn")
router = APIRouter()

# 🔥 保留一个专门用于外部请求 (如 TMDB) 的 Session
ext_session = requests.Session()
retries = Retry(total=2, backoff_factor=0.3, status_forcelist=[500, 502, 503, 504])
ext_session.mount('http://', HTTPAdapter(max_retries=retries, pool_connections=100, pool_maxsize=100))
ext_session.mount('https://', HTTPAdapter(max_retries=retries, pool_connections=100, pool_maxsize=100))

# 图片 ID 映射缓存
smart_image_cache = {}

_dn = os.path.dirname(DB_PATH)

def _img_media_type(data: bytes) -> str:
    try:
        if data[:3] == b"GIF": return "image/gif"
        if data[:3] == b"\xff\xd8\xff": return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n": return "image/png"
    except Exception:
        pass
    return "image/jpeg"

def _poster_cache_path(key: str):
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(key or ""))[-160:]
    return os.path.join(_dn, "poster_cache", safe + ".bin")

def _poster_cache_get(key: str):
    try:
        fp = _poster_cache_path(key)
        if fp and os.path.exists(fp):
            data = open(fp, "rb").read()
            return data or None
    except Exception:
        pass
    return None

def _poster_cache_put(key: str, data: bytes):
    if not data:
        return
    tmp = None
    try:
        fp = _poster_cache_path(key)
        os.makedirs(os.path.dirname(fp), exist_ok=True)
        # 临时文件 + 原子替换：并发/中断时不会留下半张图让后续请求一直读到坏字节
        tmp = fp + "." + str(threading.get_ident()) + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, fp)
    except Exception:
        try:
            if tmp and os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def extract_season_number(name: str):
    """从名称中提取季号，例如 '唐朝诡事录 - 第 2 季' -> 2"""
    m = re.search(r'第\s*(\d+)\s*季', name)
    if m: return int(m.group(1))
    m2 = re.search(r'S0*(\d+)', name, re.I)
    if m2: return int(m2.group(1))
    return None

def _api_of(which=1):
    """按台号取 Emby 适配器：仪表盘/入库卡片切到 EMBY2 时海报也要从追新取。"""
    try:
        if int(which or 1) == 2:
            from app.core import emby_multi as _em
            if _em.emby2_configured():
                return _em.adapter_of(2)
    except Exception:
        pass
    return media_api


def get_real_image_id_robust(item_id: str, which: int = 1):
    """智能 ID 转换（解决剧集封面变单集截图的问题）"""
    api = _api_of(which)
    try:
        # 🚀 替换为 media_api
        res_a = api.get(f"/Items/{item_id}", params={"Fields": "SeriesId,ParentId,SeasonId"}, timeout=3)
        if res_a.status_code == 200:
            data = res_a.json()
            if data.get("Type") == "Episode":
                if data.get("SeasonId"): 
                    season_id = data["SeasonId"]
                    s_res = api.get(f"/Items/{season_id}", timeout=2)
                    if s_res.status_code == 200 and s_res.json().get("ImageTags", {}).get("Primary"):
                        return season_id
                if data.get("SeriesId"): return data['SeriesId']
                
            if data.get("SeriesId"): return data['SeriesId']
            if data.get("Type") == "Episode" and data.get("ParentId"): return data['ParentId']
            # 电影/剧集本身/季：直接用自己的图，别再白跑 Ancestors 和 /Items 两次查询
            if data.get("Type") != "Episode":
                return item_id
    except: pass

    try:
        res_b = api.get(f"/Items/{item_id}/Ancestors", timeout=3)
        if res_b.status_code == 200:
            for ancestor in res_b.json():
                if ancestor.get("Type") == "Series": return ancestor['Id']
                if ancestor.get("Type") == "Season" and not ancestor.get("SeriesId"): return ancestor['Id']
    except: pass

    try:
        res_c = api.get("/Items", params={"Ids": item_id, "Fields": "SeriesId", "Recursive": "true"}, timeout=3)
        if res_c.status_code == 200:
            items = res_c.json().get("Items", [])
            if items and items[0].get("SeriesId"): return items[0]['SeriesId']
    except: pass

    return item_id

@router.get("/api/proxy/image/{item_id}/{img_type}")
def proxy_image(item_id: str, img_type: str):
    try:
        target_id = get_real_image_id_robust(item_id) if img_type.lower() == 'primary' else item_id
        
        # 🚀 替换为 media_api，并透传 stream=True
        params = {"maxHeight": 600, "maxWidth": 400, "quality": 90}
        resp = media_api.get(f"/Items/{target_id}/Images/{img_type}", params=params, timeout=10, stream=True)
        
        if resp.status_code == 200:
            return Response(content=resp.content, media_type=resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "public, max-age=3600"})
        
        if resp.status_code == 404 and target_id != item_id:
            fallback_resp = media_api.get(f"/Items/{item_id}/Images/{img_type}", params=params, timeout=10, stream=True)
            if fallback_resp.status_code == 200:
                 return Response(content=fallback_resp.content, media_type=fallback_resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "public, max-age=3600"})
    except Exception: pass
    return Response(status_code=404)

# 失败短负缓存：记录 (key -> 过期时间戳)，避免同一张取不到的海报被反复打上游
_smart_neg_cache = {}
_SMART_NEG_TTL = 60.0


@router.get("/api/proxy/smart_image")
def proxy_smart_image(item_id: str, name: str = "", year: str = "", type: str = "Primary", which: int = 1):
    """带磁盘缓存的智能封面代理：常看的封面取一次后不再反复打上游。"""
    w = 2 if int(which or 1) == 2 else 1
    key = "sm_%s_%s_%s" % ("" if w == 1 else "2_", item_id, str(type or "Primary").lower())
    hit = _poster_cache_get(key)
    if hit:
        return Response(content=hit, media_type=_img_media_type(hit),
                        headers={"Cache-Control": "public, max-age=604800"})
    now = time.time()
    neg_until = _smart_neg_cache.get(key)
    if neg_until and neg_until > now:
        return Response(status_code=404)
    if neg_until and neg_until <= now:
        _smart_neg_cache.pop(key, None)
    resp = _proxy_smart_image_inner(item_id, name, year, type, w)
    try:
        body = getattr(resp, "body", None)
        if resp.status_code == 200 and body:
            _poster_cache_put(key, body)
        elif resp.status_code == 404:
            if len(_smart_neg_cache) > 256:
                _smart_neg_cache.clear()
            _smart_neg_cache[key] = time.time() + _SMART_NEG_TTL
    except Exception:
        pass
    return resp


_tmdb_inflight = {}
_tmdb_inflight_lock = threading.Lock()


def _tmdb_cache_key(url: str) -> str:
    return "tm_" + url


def _fetch_tmdb_image(url: str, timeout: int = 8):
    """下载一张 TMDB 图并落盘；同 URL 并发只回源一次。成功返回 bytes，否则 None。"""
    key = _tmdb_cache_key(url)
    hit = _poster_cache_get(key)
    if hit:
        return hit
    with _tmdb_inflight_lock:
        ev = _tmdb_inflight.get(key)
        leader = ev is None
        if leader:
            ev = threading.Event()
            _tmdb_inflight[key] = ev
    if not leader:
        ev.wait(timeout + 2)
        return _poster_cache_get(key)
    try:
        r = ext_session.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
        if r.status_code == 200 and r.content:
            _poster_cache_put(key, r.content)
            return r.content
    except Exception as e:
        logger.warning(f"[海报代理] {type(e).__name__}: {e}")
    finally:
        with _tmdb_inflight_lock:
            _tmdb_inflight.pop(key, None)
        ev.set()
    return None


def prefetch_tmdb_posters(urls, workers: int = 16):
    """把一批海报预热进磁盘缓存（启动/首次访问时后台跑）；返回本次需要回源的张数。

    urls 支持三种形态：完整 https://image.tmdb.org/...、/t/p/w342/xxx.jpg、
    以及登录墙下发的 /api/proxy/tmdb_image?u=... 代理链接。
    """
    todo, seen = [], set()
    for raw in urls or []:
        s = str(raw or "").strip()
        if not s:
            continue
        if s.startswith("/api/proxy/tmdb_image"):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(s).query)
            s = (q.get("u") or [""])[0]
            if s and not s.startswith("http"):
                s = "https://image.tmdb.org" + s
        elif s.startswith("/t/") or s.startswith("/p/"):
            s = "https://image.tmdb.org" + s
        if not ("image.tmdb.org" in s or "themoviedb.org" in s):
            continue
        if s in seen:
            continue
        seen.add(s)
        if _poster_cache_get(_tmdb_cache_key(s)):
            continue
        todo.append(s)
    if not todo:
        return 0
    n = 0
    with ThreadPoolExecutor(max_workers=max(1, min(int(workers or 16), 16))) as ex:
        for _ in ex.map(_fetch_tmdb_image, todo):
            n += 1
    return n


@router.get("/api/proxy/tmdb_image")
def proxy_tmdb_image(u: str = "", w: int = 200):
    """TMDB 海报代理：磁盘缓存 + 并发去重 + 长缓存头，替代浏览器直连 image.tmdb.org。

    国内浏览器直连 image.tmdb.org 实测 1.2~1.4s/张，海报墙一屏 200+ 张要等几十秒；
    服务器回源一次落盘后本地磁盘直出（~1ms），浏览器端再缓存一年。
    """
    try:
        raw = str(u or "").strip()
        if not raw:
            return Response(status_code=404)
        if raw.startswith("http"):
            url = raw
            if not ("image.tmdb.org" in url or "themoviedb.org" in url):
                return Response(status_code=404)
        elif raw.startswith("/t/") or raw.startswith("/p/"):
            url = "https://image.tmdb.org" + raw
        else:
            url = "https://image.tmdb.org/t/p/w" + str(int(w or 200)) + raw
        hit = _poster_cache_get(_tmdb_cache_key(url))
        if not hit:
            hit = _fetch_tmdb_image(url)
        if hit:
            return Response(content=hit, media_type=_img_media_type(hit),
                            headers={"Cache-Control": "public, max-age=31536000, immutable"})
    except Exception as e:
        logger.warning(f"[海报代理] {type(e).__name__}: {e}")
    return Response(status_code=404)


def _proxy_smart_image_inner(item_id: str, name: str = "", year: str = "", type: str = "Primary", which: int = 1):
    api = _api_of(which)
    ikey = item_id if int(which or 1) == 1 else "2:%s" % item_id
    # 1. 缓存拦截 (外部链接仍使用 ext_session)
    cached_result = smart_image_cache.get(ikey)
    if cached_result and str(cached_result).startswith('http'):
        try:
            proxy = cfg.get("proxy_url")
            proxies = {"https": proxy, "http": proxy} if proxy else None
            resp = ext_session.get(cached_result, proxies=proxies, timeout=10, stream=True)
            if resp.status_code == 200:
                return Response(content=resp.content, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
        except Exception as e:
            logger.error(f"从缓存获取 TMDB 图片失败: {e}")
            pass 

    target_id = cached_result if cached_result and not str(cached_result).startswith('http') else item_id
    img_type = type
    params = {"maxWidth": 1920, "quality": 80} if img_type.lower() == 'backdrop' else {"maxHeight": 800, "maxWidth": 600, "quality": 90}
    
    if img_type.lower() == 'primary' and target_id == item_id:
        target_id = get_real_image_id_robust(target_id, which)
        
    # 2. 第 1 级防御：正常请求媒体库 (使用 media_api)
    try:
        resp = api.get(f"/Items/{target_id}/Images/{img_type}", params=params, timeout=5, stream=True)
        if resp.status_code == 200:
            return Response(content=resp.content, media_type=resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "public, max-age=86400"})
    except requests.exceptions.RequestException as e: 
        logger.debug(f"媒体库图片请求超时或断开: {e}")

    # 3. 第 2 级防御：洗版名字搜索兜底 (使用 media_api)
    clean_name = name.split(' - ')[0].strip() if name else ""
    if clean_name:
        try:
            s_resp = api.get("/Items", params={"SearchTerm": clean_name, "IncludeItemTypes": "Movie,Series,Episode", "Recursive": "true"}, timeout=5)
            if s_resp.status_code == 200:
                items = s_resp.json().get("Items", [])
                if items:
                    new_id = items[0]["Id"]
                    if items[0]["Type"] in ["Episode", "Season", "Series"]:
                        new_id = get_real_image_id_robust(new_id, which)
                    smart_image_cache[ikey] = new_id 
                    
                    n_resp = api.get(f"/Items/{new_id}/Images/{img_type}", params=params, timeout=5, stream=True)
                    if n_resp.status_code == 200:
                        return Response(content=n_resp.content, media_type=n_resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "public, max-age=86400"})
        except requests.exceptions.RequestException: pass

    # 4. 第 3 级防御：TMDB 终极兜底 (外部请求，保留 ext_session)
    tmdb_key = cfg.get("tmdb_api_key")
    season_num = extract_season_number(name)

    if clean_name and tmdb_key:
        try:
            proxy = cfg.get("proxy_url")
            proxies = {"https": proxy, "http": proxy} if proxy else None
            
            tmdb_url = f"https://api.themoviedb.org/3/search/multi?api_key={tmdb_key}&language=zh-CN&query={urllib.parse.quote(clean_name)}"
            t_resp = ext_session.get(tmdb_url, proxies=proxies, timeout=5)
            
            if t_resp.status_code == 200:
                results = t_resp.json().get("results", [])
                for res in results:
                    if res.get("media_type") == "tv" and season_num is not None and img_type.lower() == 'primary':
                        tv_id = res.get("id")
                        season_url = f"https://api.themoviedb.org/3/tv/{tv_id}/season/{season_num}?api_key={tmdb_key}&language=zh-CN"
                        s_resp = ext_session.get(season_url, proxies=proxies, timeout=5)
                        if s_resp.status_code == 200:
                            s_data = s_resp.json()
                            if s_data.get("poster_path"):
                                final_url = f"https://image.tmdb.org/t/p/w500{s_data['poster_path']}"
                                smart_image_cache[ikey] = final_url
                                final_resp = ext_session.get(final_url, proxies=proxies, timeout=8, stream=True)
                                if final_resp.status_code == 200:
                                    return Response(content=final_resp.content, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

                    if res.get("media_type") in ["movie", "tv"]:
                        img_path = res.get("backdrop_path") if img_type.lower() == 'backdrop' else res.get("poster_path")
                        if img_path:
                            tmdb_img_url = f"https://image.tmdb.org/t/p/w500{img_path}"
                            smart_image_cache[ikey] = tmdb_img_url 
                            
                            final_resp = ext_session.get(tmdb_img_url, proxies=proxies, timeout=8, stream=True)
                            if final_resp.status_code == 200:
                                return Response(content=final_resp.content, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
                        break
        except requests.exceptions.RequestException as e:
            logger.error(f"TMDB 兜底网络异常 [{clean_name}]: {e}")
            
    return Response(status_code=404)

@router.get("/api/proxy/user_image/{user_id}")
def proxy_user_image(user_id: str, tag: str = None):
    try:
        params = {"quality": 82, "maxHeight": 200, "maxWidth": 200}
        if tag: params["tag"] = tag
        # 限制输出尺寸，避免大动图拖慢/超时；Emby 对 maxHeight/maxWidth 才生效。
        host = str(cfg.get("emby_host") or "").rstrip("/")
        key = cfg.get("emby_api_key")
        if not host or not key:
            return Response(status_code=404)
        params["api_key"] = key
        resp = requests.get(f"{host}/emby/Users/{user_id}/Images/Primary", params=params, timeout=8)
        if resp.status_code == 200:
            return Response(content=resp.content, media_type=resp.headers.get("Content-Type", "image/jpeg"))
    except: pass
    return Response(status_code=404)