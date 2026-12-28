import requests
import datetime
import logging
import threading
import time
import sqlite3
import json
from concurrent.futures import ThreadPoolExecutor, as_completed, wait as futures_wait
from app.core.config import cfg
from app.core.database import DB_PATH

# 初始化日志记录器
logger = logging.getLogger("uvicorn")

class CalendarService:
    def __init__(self):
        # 内存缓存结构: { offset: {'data': ..., 'time': timestamp} }
        self._cache = {}
        self._cache_lock = threading.Lock()
        # 同一周的抓取只允许一个后台任务，避免多个访客同时触发把 TMDB 打爆
        self._refresh_lock = threading.Lock()
        self._refreshing = set()
        # 管理员 ID 缓存，避免每抓一部剧都调一次 /Users
        self._admin_cache = (0, "", "")
        self._server_id_cache = (0.0, "")

        # 🔥 启动后台守护线程：定时执行全量同步
        self._start_background_sync()

    def _refresh_offset(self, week_offset):
        """按周偏移在后台刷新一周排期（不阻塞调用方）。"""
        api_key = cfg.get("tmdb_api_key")
        if not api_key:
            return
        target_date = datetime.date.today() + datetime.timedelta(weeks=week_offset)
        start_of_week = target_date - datetime.timedelta(days=target_date.weekday())
        end_of_week = start_of_week + datetime.timedelta(days=6)
        self._trigger_refresh(week_offset, start_of_week, end_of_week, api_key)

    def _start_background_sync(self):
        """
        后台独立线程：每隔 12 小时自动拉取 TMDB 排期并落盘。
        防止用户在服务器重启或长时间未访问后，首次打开页面加载过慢。
        """
        def sync_task():
            # 延迟 15 秒启动，确保系统核心组件（如数据库、网络代理）已就绪
            time.sleep(15)
            while True:
                try:
                    logger.info("🔄 [定时任务] 开始在后台自动刷新追剧日历缓存...")
                    # 强制同步本周 (0) 和 下周 (1) 的数据
                    self._refresh_offset(0)
                    self._refresh_offset(1)
                    logger.info("✅ [定时任务] 追剧日历后台更新成功，数据已持久化至 SQLite。")
                except Exception as e:
                    logger.error(f"❌ [定时任务] 后台同步日历失败: {e}")

                # 休眠 12 小时 (43200秒)
                time.sleep(43200)

        # daemon=True 确保主进程退出时线程能正常销毁
        t = threading.Thread(target=sync_task, daemon=True)
        t.start()

    def _get_proxies(self):
        """获取全局代理配置，用于 TMDB 请求"""
        proxy = cfg.get("proxy_url")
        if proxy:
            return {"http": proxy, "https": proxy}
        return None

    def mark_episode_ready(self, series_id, season, episode):
        """
        Webhook 联动接口：当 Emby 有新剧集入库时被调用。
        直接修改本地数据库状态，实现红灯变绿灯的实时感。
        """
        # WAL + 忙等待 + 重试：大批量入库时 webhook 会并发点亮很多集，
        # 原来默认 5 秒超时且一次失败就报错，日志刷满 database is locked。
        for attempt in range(4):
            conn = None
            try:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                conn.execute("PRAGMA busy_timeout=10000")
                c = conn.cursor()
                # 根据系列ID、季、集 精准更新状态为 ready
                c.execute('''UPDATE tv_calendar_cache 
                             SET status = 'ready' 
                             WHERE series_id = ? AND season = ? AND episode = ?''', 
                          (series_id, season, episode))
                conn.commit()
                # 清理内存缓存，确保下次刷新页面时读到最新状态
                with self._cache_lock:
                    self._cache.clear()
                logger.info(f"🟢 [日历联动] Webhook 触发成功，已点亮绿灯: SeriesId={series_id} S{season}E{episode}")
                return
            except sqlite3.OperationalError as e:
                if "locked" in str(e).lower() and attempt < 3:
                    time.sleep(0.35 * (attempt + 1))
                    continue
                logger.warning(f"❌ 日历状态更新失败: {e}")
                return
            except Exception as e:
                logger.error(f"❌ 日历状态更新失败: {e}")
                return
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    def get_weekly_calendar(self, force_refresh=False, week_offset=0):
        """
        核心方法：获取周历数据
        逻辑流：内存缓存 -> 本地 SQLite 缓存 -> TMDB API (异步抓取)
        """
        now = time.time()
        # 缓存生存时间，默认 24 小时
        cache_ttl = int(cfg.get("calendar_cache_ttl") or 86400)

        # 1. 第一层防御：检查内存二级缓存
        if not force_refresh:
            with self._cache_lock:
                cached_item = self._cache.get(week_offset)
                if cached_item and (now - cached_item['time'] < cached_item.get('ttl', cache_ttl)):
                    return cached_item['data']

        api_key = cfg.get("tmdb_api_key")
        if not api_key:
            return {"error": "未配置 TMDB API Key，请在设置中配置"}

        # 2. 计算目标周的日期范围
        target_date = datetime.date.today() + datetime.timedelta(weeks=week_offset)
        start_of_week = target_date - datetime.timedelta(days=target_date.weekday())
        end_of_week = start_of_week + datetime.timedelta(days=6)
        
        # 3. 先读本地 SQLite 缓存（不再先问 Emby，命中缓存时零上游请求）
        week_data = {i: [] for i in range(7)}
        start_date_str = start_of_week.strftime("%Y-%m-%d")
        end_date_str = end_of_week.strftime("%Y-%m-%d")
        
        has_db_data = False
        try:
            conn = sqlite3.connect(DB_PATH, timeout=15)
            c = conn.cursor()
            c.execute("SELECT status, data_json FROM tv_calendar_cache WHERE air_date >= ? AND air_date <= ?", 
                      (start_date_str, end_date_str))
            rows = c.fetchall()
            
            # 有缓存就先用旧数据；即使 force_refresh 也只做后台刷新，不阻塞请求
            if rows:
                has_db_data = True
                for row in rows:
                    db_status = row[0]
                    item_data = json.loads(row[1])
                    # 用最新的 DB 状态（可能被 Webhook 修改过）覆盖 JSON 里的原始状态
                    item_data["status"] = db_status
                    
                    try:
                        air_date_obj = datetime.datetime.strptime(item_data["air_date"], "%Y-%m-%d").date()
                        day_index = (air_date_obj - start_of_week).days
                        if 0 <= day_index <= 6:
                            week_data[day_index].append(item_data)
                    except: continue
            conn.close()
        except Exception as e:
            logger.error(f"SQLite 读取异常: {e}")

        # 4. 本地无数据或强制刷新：后台抓取，立即返回现有数据/空骨架，前端自动轮询
        refreshing = False
        if (not has_db_data) or force_refresh:
            refreshing = self._trigger_refresh(week_offset, start_of_week, end_of_week, api_key)

        # 5. 兜底同步抓取实现（已停用，仅保留作离线参考；线上统一走 _refresh_week 后台线程）
        if False and (not has_db_data or force_refresh):
            week_data = {i: [] for i in range(7)} # 重置结果集
            proxies = self._get_proxies()
            
            with ThreadPoolExecutor(max_workers=20) as executor:
                future_to_series = {
                    executor.submit(self._fetch_series_status, s, api_key, start_of_week, end_of_week, proxies): s 
                    for s in continuing_series
                }
                
                for future in as_completed(future_to_series):
                    try:
                        results = future.result()
                        if results:
                            for item in results:
                                idx = item['day_index']
                                if 0 <= idx <= 6:
                                    week_data[idx].append(item['data'])
                    except Exception as e:
                        logger.error(f"TMDB Fetcher Task Error: {e}")
            
            # 🔥 数据持久化：将新抓取的数据存入 SQLite
            try:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                c = conn.cursor()
                for i in range(7):
                    for data_dict in week_data[i]:
                        s_id = data_dict.get("series_id")
                        sn = data_dict.get("season")
                        en = data_dict.get("episode")
                        air_d = data_dict.get("air_date")
                        stat = data_dict.get("status")
                        
                        if s_id and sn is not None and en is not None:
                            id_key = f"{s_id}_{sn}_{en}"
                            c.execute('''INSERT OR REPLACE INTO tv_calendar_cache 
                                         (id, series_id, season, episode, air_date, status, data_json) 
                                         VALUES (?, ?, ?, ?, ?, ?, ?)''', 
                                      (id_key, s_id, sn, en, air_d, stat, json.dumps(data_dict)))
                conn.commit()
                conn.close()
            except Exception as e:
                logger.error(f"SQLite 写入异常: {e}")

        # 6. 智能去重与多集聚合逻辑 (例如 S01E01-E02)
        for i in range(7):
            raw_items = week_data[i]
            if not raw_items: continue

            grouped = {}
            for item in raw_items:
                key = (item.get('tmdb_id') or item['series_id'], item['season'])
                if key not in grouped:
                    grouped[key] = []
                grouped[key].append(item)
            
            merged_items = []
            for key, group in grouped.items():
                # 排序保证连号集数能正确展示
                sorted_eps = sorted(group, key=lambda x: x['episode'])
                if not sorted_eps: continue

                if len(sorted_eps) == 1:
                    merged_items.append(sorted_eps[0])
                else:
                    first, last = sorted_eps[0], sorted_eps[-1]
                    merged = first.copy()
                    merged['episode'] = f"{first['episode']}-{last['episode']}"
                    merged['ep_name'] = None 
                    # 只要有一集缺失，整体就标记为缺失
                    statuses = [x['status'] for x in sorted_eps]
                    if 'missing' in statuses: merged['status'] = 'missing'
                    elif 'ready' in statuses: merged['status'] = 'ready'
                    else: merged['status'] = 'upcoming'
                    merged_items.append(merged)
            
            # 按集数排序并更新结果集
            week_data[i] = sorted(merged_items, key=lambda x: str(x['episode']))

        # 7. 最终响应格式化
        final_days = []
        week_dates = [start_of_week + datetime.timedelta(days=i) for i in range(7)]
        today_real = datetime.date.today()
        
        for i in range(7):
            final_days.append({
                "date": week_dates[i].strftime("%Y-%m-%d"),
                "weekday_cn": ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][i],
                "is_today": week_dates[i] == today_real, 
                "items": week_data[i]
            })
        
        # 获取 Emby 基本地址
        emby_url = (cfg.get("emby_public_url") or cfg.get("emby_host") or "").rstrip('/')

        # 动态获取当前 Emby 的 ServerId 用于前端跳转播放（缓存 10 分钟，避免每次请求都等上游）
        server_id = ""
        sid_ts, sid_val = self._server_id_cache
        if sid_val and now - sid_ts < 600:
            server_id = sid_val
        else:
            try:
                key, host = cfg.get("emby_api_key"), cfg.get("emby_host")
                sys_res = requests.get(f"{host}/emby/System/Info?api_key={key}", timeout=3)
                if sys_res.status_code == 200:
                    server_id = sys_res.json().get("Id", "")
                    self._server_id_cache = (now, server_id)
            except Exception:
                pass

        result = {
            "days": final_days, 
            "emby_url": emby_url,
            "server_id": server_id,
            "date_range": f"{start_of_week.strftime('%m/%d')} - {end_of_week.strftime('%m/%d')}",
            "current_ttl": cache_ttl,
            "refreshing": bool(refreshing),
        }
        
        # 写入内存缓存：后台刷新中只短暂缓存，让前端轮询尽快拿到新数据
        with self._cache_lock:
            self._cache[week_offset] = {'data': result, 'time': now, 'ttl': (3 if refreshing else cache_ttl)}
            
        return result

    def _trigger_refresh(self, week_offset, start_of_week, end_of_week, api_key):
        """启动（或复用）单飞后台刷新任务；立即返回 True 表示刷新进行中。"""
        with self._refresh_lock:
            if week_offset not in self._refreshing:
                self._refreshing.add(week_offset)
                threading.Thread(
                    target=self._refresh_worker,
                    args=(week_offset, start_of_week, end_of_week, api_key),
                    daemon=True, name="cal-refresh",
                ).start()
        return True

    def _refresh_worker(self, week_offset, start_of_week, end_of_week, api_key):
        try:
            self._refresh_week(week_offset, start_of_week, end_of_week, api_key)
        finally:
            with self._refresh_lock:
                self._refreshing.discard(week_offset)

    def _refresh_week(self, week_offset, start_of_week, end_of_week, api_key):
        """后台抓取一周排期并落库；失败只记日志，不影响已返回的旧缓存。"""
        try:
            continuing_series = self._get_emby_continuing_series()
            if not continuing_series:
                return
            # 限制单次抓取数量，避免上百部连载剧把 TMDB 拖到超时/限流
            series_list = continuing_series[:150]
            proxies = self._get_proxies()
            week_data = {i: [] for i in range(7)}
            executor = ThreadPoolExecutor(max_workers=16)
            try:
                future_map = {
                    executor.submit(self._fetch_series_status, s, api_key, start_of_week, end_of_week, proxies): s
                    for s in series_list
                }
                done, pending = futures_wait(future_map.keys(), timeout=60)
                for f in pending:
                    f.cancel()
                for future in done:
                    try:
                        results = future.result()
                        if results:
                            for item in results:
                                idx = item['day_index']
                                if 0 <= idx <= 6:
                                    week_data[idx].append(item['data'])
                    except Exception as e:
                        logger.error(f"TMDB Fetcher Task Error: {e}")
            finally:
                executor.shutdown(wait=False)

            # 数据持久化：将新抓取的数据存入 SQLite
            try:
                conn = sqlite3.connect(DB_PATH, timeout=15)
                c = conn.cursor()
                for i in range(7):
                    for data_dict in week_data[i]:
                        s_id = data_dict.get("series_id")
                        sn = data_dict.get("season")
                        en = data_dict.get("episode")
                        air_d = data_dict.get("air_date")
                        stat = data_dict.get("status")
                        if s_id and sn is not None and en is not None:
                            id_key = f"{s_id}_{sn}_{en}"
                            c.execute('''INSERT OR REPLACE INTO tv_calendar_cache 
                                         (id, series_id, season, episode, air_date, status, data_json) 
                                         VALUES (?, ?, ?, ?, ?, ?, ?)''',
                                      (id_key, s_id, sn, en, air_d, stat, json.dumps(data_dict)))
                conn.commit()
                conn.close()
            except Exception as e:
                logger.error(f"SQLite 写入异常: {e}")

            with self._cache_lock:
                self._cache.pop(week_offset, None)
        except Exception as e:
            logger.error(f"追剧日历后台刷新失败: {e}")

    def _get_emby_continuing_series(self):
        """从 Emby 获取所有状态为 Continuing 的剧集"""
        key, host = cfg.get("emby_api_key"), cfg.get("emby_host")
        user_id = self._get_admin_id()
        if not key or not host or not user_id: return []

        try:
            url = f"{host}/emby/Users/{user_id}/Items"
            params = {
                "IncludeItemTypes": "Series",
                "Recursive": "true",
                "Fields": "ProviderIds,Status",
                "IsVirtual": "false",
                "api_key": key
            }
            res = requests.get(url, params=params, timeout=10)
            if res.status_code == 200:
                items = res.json().get("Items", [])
                return [i for i in items if i.get("Status") == "Continuing" and i.get("ProviderIds", {}).get("Tmdb")]
        except Exception as e:
            logger.error(f"Emby API 请求失败: {e}")
            return []
        return []

    def _fetch_series_status(self, series, api_key, start_date, end_date, proxies):
        """抓取 TMDB 数据并对比本地库存"""
        tmdb_id = series.get("ProviderIds", {}).get("Tmdb")
        if not tmdb_id: return []

        try:
            # 1. 抓取剧集基本信息，提取剧集总简介 (series_overview) 用于前端兜底
            url_series = f"https://api.themoviedb.org/3/tv/{tmdb_id}?api_key={api_key}&language=zh-CN"
            res_series = requests.get(url_series, timeout=5, proxies=proxies)
            if res_series.status_code != 200: return []
            
            data_series = res_series.json()
            series_overview = data_series.get("overview") 
            
            # 2. 锁定目标季（抓取最后播出的和下次播出的季）
            target_seasons = set()
            if data_series.get("last_episode_to_air"):
                target_seasons.add(data_series["last_episode_to_air"].get("season_number"))
            if data_series.get("next_episode_to_air"):
                target_seasons.add(data_series["next_episode_to_air"].get("season_number"))
            if not target_seasons and data_series.get("seasons"):
                target_seasons.add(data_series["seasons"][-1].get("season_number"))

            final_episodes = []
            episode_set = None

            # 3. 遍历目标季，筛选出本周更新的单集
            for season_num in target_seasons:
                if season_num is None: continue
                url_season = f"https://api.themoviedb.org/3/tv/{tmdb_id}/season/{season_num}?api_key={api_key}&language=zh-CN"
                res_season = requests.get(url_season, timeout=5, proxies=proxies)
                if res_season.status_code != 200: continue
                
                episodes_list = res_season.json().get("episodes", [])
                for ep in episodes_list:
                    air_date_str = ep.get("air_date")
                    if not air_date_str: continue
                    
                    try:
                        air_date = datetime.datetime.strptime(air_date_str, "%Y-%m-%d").date()
                        if start_date <= air_date <= end_date:
                            # 物理校验：整部剧只拉一次 Emby 集列表，再在内存里比对
                            if episode_set is None:
                                episode_set = self._get_emby_episode_set(series["Id"])
                            has_file = (ep["season_number"], ep["episode_number"]) in episode_set
                            
                            today = datetime.date.today()
                            status = "ready" if has_file else "missing" if air_date < today else "today" if air_date == today else "upcoming"

                            final_episodes.append({
                                "day_index": (air_date - start_date).days,
                                "data": {
                                    "series_name": series.get("Name"),
                                    "series_id": series.get("Id"),
                                    "tmdb_id": tmdb_id,
                                    "ep_name": ep.get("name"),
                                    "season": ep["season_number"],
                                    "episode": ep["episode_number"],
                                    "air_date": ep.get("air_date"),
                                    "poster_path": data_series.get("poster_path"),
                                    "status": status,
                                    "overview": ep.get("overview"),
                                    "series_overview": series_overview # 🔥 注入剧集总简介
                                }
                            })
                    except: continue
            return final_episodes
        except: return []

    def _get_emby_episode_set(self, series_id):
        """一次拉取整部剧的集列表，返回 {(季, 集)} 集合，避免每集都请求一次 Emby。"""
        key, host = cfg.get("emby_api_key"), cfg.get("emby_host")
        user_id = self._get_admin_id()
        found = set()
        if not key or not host or not user_id: return found
        try:
            url = f"{host}/emby/Users/{user_id}/Items"
            params = {
                "ParentId": series_id,
                "Recursive": "true",
                "IncludeItemTypes": "Episode",
                "Fields": "Path,MediaSources,LocationType",
                "api_key": key
            }
            res = requests.get(url, params=params, timeout=5)
            if res.status_code == 200:
                for item in res.json().get("Items", []):
                    if item.get("LocationType", "") == "Virtual": continue
                    if item.get("IsMissing", False): continue
                    if item.get("Path") or item.get("MediaSources"):
                        found.add((item.get("ParentIndexNumber"), item.get("IndexNumber")))
        except Exception:
            pass
        return found

    def _check_emby_has_episode(self, series_id, season, episode):
        """[兼容旧调用] 判断某集是否已有物理文件。"""
        return (season, episode) in self._get_emby_episode_set(series_id)

    def _get_admin_id(self):
        """获取第一个管理员的 ID（缓存 10 分钟）"""
        now = time.time()
        ts, val, key_sig = self._admin_cache
        cur_sig = f"{cfg.get('emby_host')}|{cfg.get('emby_api_key')}"
        if val and now - ts < 600 and key_sig == cur_sig:
            return val
        key, host = cfg.get("emby_api_key"), cfg.get("emby_host")
        try:
            res = requests.get(f"{host}/emby/Users?api_key={key}", timeout=3)
            if res.status_code == 200:
                users = res.json()
                uid = next((u['Id'] for u in users if u.get("Policy", {}).get("IsAdministrator")), users[0]['Id'])
                self._admin_cache = (now, uid, cur_sig)
                return uid
        except Exception:
            pass
        return None

# 单例实例化
calendar_service = CalendarService()