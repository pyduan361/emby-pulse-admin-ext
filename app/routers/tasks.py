import sqlite3
import requests
import asyncio
import datetime
import time
from fastapi import APIRouter, Request
from pydantic import BaseModel
from app.core.config import cfg
from app.core.database import DB_PATH, query_db, add_sys_notification
from app.core.media_adapter import media_api
from app.services.bot_service import bot

router = APIRouter()

# ==========================================
# 1. 基础字典 (涵盖常见官方任务与百大主流插件)
# ==========================================
COMMON_TASK_DICT = {
    "Scan media library": "扫描媒体库",
    "Refresh Guide": "刷新电视指南",
    "Refresh channels": "刷新直播频道",
    "Clean up collections and playlists": "清理合集与播放列表",
    "Refresh people": "刷新演员与人物信息",
    "Refresh network shows": "刷新网络剧集",
    "Clean up image cache": "清理图像缓存",
    "Download missing subtitles": "下载缺失的字幕",
    "Extract chapter images": "提取视频章节图片",
    "Refresh local IP addresses": "刷新本地 IP 地址",
    "Check for application updates": "检查系统更新",
    "Check for plugin updates": "检查插件更新",
    "Optimize database": "优化数据库结构",
    "Vacuum database": "压缩与清理数据库 (Vacuum)",
    "Remove old watch history": "移除陈旧的播放历史",
    "Sync Playstate": "同步播放状态",
    "Update Plugins": "自动更新插件",
    "Update server": "自动更新服务器",
    "Cache images": "缓存图像",
    "Backup database": "备份服务器数据库",
    "Auto Organize": "自动整理媒体",
    "Generate Intro Video": "生成片头视频",
    "Rotate log file": "轮转并清理日志文件",
    "Clean up sync directories": "清理同步目录",
    "Convert media": "转换媒体格式",
    "Refresh library metadata": "刷新媒体库元数据",
    "Scan local network": "扫描本地局域网设备",
    "Download missing plugin updates": "下载缺失的插件更新",
    "Remove old sync jobs": "移除陈旧的同步任务",
    
    "Scrape Jav": "JavScraper 搜刮器同步",
    "Update JavScraper Index": "更新 JavScraper 索引",
    "MetaTube: Update Subscriptions": "MetaTube: 更新订阅",
    "MetaTube: Auto Update Metadata": "MetaTube: 自动更新元数据",
    "TMDb: Refresh metadata": "TMDb: 刷新元数据",
    "TheMovieDb: Refresh metadata": "TheMovieDb: 刷新元数据",
    "OMDb: Refresh metadata": "OMDb: 刷新元数据",
    "TVDb: Refresh metadata": "TVDb: 刷新元数据",
    "Douban: Refresh metadata": "豆瓣(Douban): 刷新元数据",
    "Bgm.tv: Refresh metadata": "Bgm.tv: 刷新动漫元数据",
    "Bangumi: Refresh metadata": "Bangumi: 刷新动漫元数据",
    "AniDB: Refresh metadata": "AniDB: 刷新动漫元数据",
    "Kitsu: Refresh metadata": "Kitsu: 刷新动漫元数据",
    
    "Open Subtitles: Download missing subtitles": "Open Subtitles: 下载缺失字幕",
    "Subscene: Download missing subtitles": "Subscene: 下载缺失字幕",
    "Shooter: Download missing subtitles": "伪射手(Shooter): 下载缺失字幕",
    "Thunder: Download missing subtitles": "迅雷(Thunder): 下载缺失字幕",
    "Fanart.tv: Download missing images": "Fanart.tv: 下载缺失的海报与艺术图",
    "Screen Grabber: Extract chapter images": "截屏器: 提取视频章节预览图",
    
    "Trakt.tv: Sync Library": "Trakt.tv: 同步媒体库",
    "Trakt.tv: Import Playstates": "Trakt.tv: 导入播放状态",
    "Trakt: Sync Library": "Trakt: 同步媒体库",
    "Trakt: Import Playstates": "Trakt: 导入播放状态",
    "Auto Box Sets: Create Collections": "Auto Box Sets: 自动创建电影合集",
    "Intro Skipper: Analyze Audio": "跳过片头(Intro Skipper): 分析音频指纹",
    "Intro Skipper: Analyze Video": "跳过片头(Intro Skipper): 分析视频画面",
    "Theme Songs: Download theme songs": "主题曲: 下载剧集主题曲",
    "Theme Videos: Download theme videos": "主题视频: 下载剧集主题背景视频",
    
    "Playback Reporting: Backup database": "播放统计: 备份统计数据库",
    "Playback Reporting: Aggregate Data": "播放统计: 聚合计算历史数据",
    "EmbyStat: Refresh data": "EmbyStat: 刷新统计数据",
    "Statistics: Calculate statistics": "数据看板: 计算全站数据",
    "Statistics: Clean up old data": "数据看板: 清理过期数据",
    "Webhooks: Send test webhook": "Webhooks: 发送测试通知",
    "Slack: Send test notification": "Slack: 发送测试通知",
    "Telegram: Send test notification": "Telegram: 发送测试通知",
    "Discord: Send test notification": "Discord: 发送测试通知",
    
    "M3U: Refresh guide": "M3U: 刷新直播节目单",
    "XmlTV: Refresh guide": "XmlTV: 刷新直播节目单",
    "HDHomeRun: Refresh guide": "HDHomeRun: 刷新直播节目单"
}

# ==========================================
# 🔥 新增：任务通知配置模块
# ==========================================
def ensure_task_config_schema():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS task_config (key TEXT PRIMARY KEY, value TEXT)''')
        c.execute("INSERT OR IGNORE INTO task_config (key, value) VALUES ('enable_notify', '1')")
        conn.commit()
        conn.close()
    except Exception as e: pass

ensure_task_config_schema()

class TaskConfigModel(BaseModel):
    enable_notify: bool

@router.get("/api/tasks/config")
async def get_task_config(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        row = c.execute("SELECT value FROM task_config WHERE key = 'enable_notify'").fetchone()
        conn.close()
        return {"status": "success", "enable_notify": row[0] == '1' if row else True}
    except Exception as e: return {"status": "error"}

@router.post("/api/tasks/config")
async def set_task_config(data: TaskConfigModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        val = '1' if data.enable_notify else '0'
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO task_config (key, value) VALUES ('enable_notify', ?)", (val,))
        conn.commit()
        conn.close()
        return {"status": "success"}
    except Exception as e: return {"status": "error"}


# ==========================================
# 🔥 优化：带开关拦截的后台守护进程
# ==========================================
_task_last_end_times = {}
_poller_initialized = False

def fetch_emby_tasks():
    try: return media_api.get("/ScheduledTasks", timeout=5).json()
    except: return None

async def poll_emby_tasks():
    global _task_last_end_times, _poller_initialized
    while True:
        try:
            tasks = await asyncio.to_thread(fetch_emby_tasks)
            if tasks:
                custom_trans_rows = query_db("SELECT original_name, translated_name FROM task_translations")
                custom_dict = {r['original_name']: r['translated_name'] for r in custom_trans_rows} if custom_trans_rows else {}

                for t in tasks:
                    tid = t.get('Id')
                    orig_name = t.get('Name', '')
                    display_name = custom_dict.get(orig_name, COMMON_TASK_DICT.get(orig_name, orig_name))
                    
                    last_result = t.get("LastExecutionResult")
                    if last_result:
                        end_time = last_result.get("EndTimeUtc")
                        status = last_result.get("Status", "Unknown")
                        
                        if _poller_initialized and end_time:
                            prev_end = _task_last_end_times.get(tid)
                            if prev_end and end_time != prev_end:
                                
                                # 🔥 检查是否开启了推送开关
                                notify_enabled = True
                                try:
                                    conn = sqlite3.connect(DB_PATH, timeout=15)
                                    c = conn.cursor()
                                    row = c.execute("SELECT value FROM task_config WHERE key = 'enable_notify'").fetchone()
                                    if row and row[0] == '0': notify_enabled = False
                                    conn.close()
                                except: pass

                                # 站内通知始终记录（面板「通知」里可回查），
                                # 只有 TG/企微推送受 task_config.enable_notify 控制
                                now_str = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                                if status == "Completed":
                                    try: add_sys_notification("system", f"任务完成: {display_name}", f"Emby 后台作业正常执行完毕", "/tasks")
                                    except: pass
                                    if notify_enabled:
                                        # 任务执行状态属于系统通知：走运营 bot，不发到会员主 bot @moli_pulse_bot
                                        try: bot.send_ops_message("sys_notify", f"✅ <b>任务执行完成</b>\n\n📌 <b>任务</b>: {display_name}\n⏱️ <b>时间</b>: {now_str}\n📊 <b>状态</b>: 成功", platform="all")
                                        except: pass
                                elif status == "Failed":
                                    try: add_sys_notification("system", f"任务失败: {display_name}", f"Emby 后台作业执行异常，请检查", "/tasks")
                                    except: pass
                                    if notify_enabled:
                                        # 任务执行状态属于系统通知：走运营 bot，不发到会员主 bot @moli_pulse_bot
                                        try: bot.send_ops_message("sys_notify", f"❌ <b>任务执行失败</b>\n\n📌 <b>任务</b>: {display_name}\n⏱️ <b>时间</b>: {now_str}\n⚠️ <b>警告</b>: 运行异常，请前往后台检查 Emby 日志", platform="all")
                                        except: pass
                        
                        if end_time:
                            _task_last_end_times[tid] = end_time
                            
                _poller_initialized = True
        except Exception as e: pass
        await asyncio.sleep(5)

@router.on_event("startup")
async def start_task_poller():
    asyncio.create_task(poll_emby_tasks())


# ==========================================
# 2. 初始化自定义别名表
# ==========================================
def ensure_task_translation_schema():
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        c = conn.cursor()
        c.execute('''CREATE TABLE IF NOT EXISTS task_translations (
                        original_name TEXT PRIMARY KEY,
                        translated_name TEXT
                    )''')
        conn.commit()
        conn.close()
    except Exception as e:
        pass

ensure_task_translation_schema()

class TranslationModel(BaseModel):
    original_name: str
    translated_name: str

@router.post("/api/tasks/translate")
async def translate_task(data: TranslationModel, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    
    orig = data.original_name.strip()
    trans = data.translated_name.strip()
    if not orig: return {"status": "error", "message": "原名不能为空"}
    
    try:
        if trans:
            query_db("INSERT OR REPLACE INTO task_translations (original_name, translated_name) VALUES (?, ?)", (orig, trans))
        else:
            query_db("DELETE FROM task_translations WHERE original_name = ?", (orig,))
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ==========================================
# 3. 核心 API：获取并应用混合翻译
# ==========================================
CAT_TRANS = {
    "Library": "媒体库扫描", "Application": "系统与应用",
    "Maintenance": "日常维护", "Live TV": "电视直播",
    "Sync": "状态同步", "Plugins": "插件自动化"
}


def _iso_local(v):
    """Emby 的 UTC 时间串 → 北京时间 'YYYY-MM-DD HH:MM:SS'（解析失败原样返回）。"""
    s = str(v or "").strip()
    if not s:
        return ""
    try:
        raw = s[:-1] if s.endswith("Z") else s
        if "." in raw:
            head, frac = raw.split(".", 1)
            frac = "".join(ch for ch in frac if ch.isdigit())[:6].ljust(6, "0")
            raw = head + "." + frac
        dt = datetime.datetime.fromisoformat(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
        if s.endswith("Z") or s.endswith("+00:00"):
            dt = dt + datetime.timedelta(hours=8)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return s


def _build_task_groups(tasks):
    """把 /ScheduledTasks 原始列表翻成中文分组 + 扁平列表。"""
    custom_trans_rows = query_db("SELECT original_name, translated_name FROM task_translations")
    custom_dict = {r['original_name']: r['translated_name'] for r in custom_trans_rows} if custom_trans_rows else {}
    groups = {}
    flat = []
    for t in tasks:
        cat = t.get('Category', '未分类')
        orig_name = t.get('Name', '')
        t['OriginalName'] = orig_name
        if orig_name in custom_dict:
            t['Name'] = custom_dict[orig_name]
        elif orig_name in COMMON_TASK_DICT:
            t['Name'] = COMMON_TASK_DICT[orig_name]
        if cat not in groups:
            groups[cat] = []
        groups[cat].append(t)
        flat.append(t)
    result = [{"title": cat_trans.get(k, k), "tasks": v} for k, v in groups.items()]
    return result, flat


def _record_emby_runs(flat):
    """把各计划任务最近一次执行结果幂等写入 task_runs（任务中心最近任务/失败明细）。"""
    try:
        from app.services import task_runs
        for t in flat or []:
            r = t.get('LastExecutionResult') or {}
            end = r.get('EndTimeUtc')
            if not end:
                continue
            st = r.get('Status') or ''
            task_runs.record(
                "emby:" + str(t.get('Id') or ''),
                str(t.get('Name') or t.get('OriginalName') or '计划任务'),
                st,
                started_at=_iso_local(r.get('StartTimeUtc') or ''),
                finished_at=_iso_local(end),
                detail=str(t.get('Description') or '')[:80],
                extra={"emby_id": str(t.get('Id') or ''), "category": t.get('Category') or ''},
            )
    except Exception:
        pass


def _fmt_epoch(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts or 0)))
    except Exception:
        return ""


def _fmt_rel_time(s):
    """'YYYY-MM-DD HH:MM:SS' → 今天 14:02 / 昨天 03:30 / 12-25 18:00。"""
    try:
        dt = datetime.datetime.strptime(str(s or "")[:19], "%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(s or "")[11:16]
    now = datetime.datetime.now()
    hm = dt.strftime("%H:%M")
    if dt.date() == now.date():
        return "今天 " + hm
    if dt.date() == (now.date() - datetime.timedelta(days=1)):
        return "昨天 " + hm
    return dt.strftime("%m-%d %H:%M")


@router.get("/api/tasks")
async def get_tasks(request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        res = media_api.get("/ScheduledTasks", timeout=5)
        tasks = res.json()
        result, flat = _build_task_groups(tasks)
        _record_emby_runs(flat)
        return {"status": "success", "data": result}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@router.get("/api/tasks/overview")
async def tasks_overview(request: Request):
    """任务中心首屏：计划任务分组 + 运行中（Emby 任务 / 批量任务）+ 失败明细 + 最近任务。"""
    if not request.session.get("user"):
        return {"status": "error"}
    try:
        from app.services import task_runs
        groups, flat = [], []
        emby_err = ""
        try:
            res = media_api.get("/ScheduledTasks", timeout=5)
            if res is not None and getattr(res, "status_code", 0) == 200:
                groups, flat = _build_task_groups(res.json())
                _record_emby_runs(flat)
            else:
                emby_err = "Emby 未返回任务列表"
        except Exception as _e:
            emby_err = "Emby 未返回任务列表"

        running = []
        for t in flat:
            if t.get('State') == 'Running':
                last = t.get('LastExecutionResult') or {}
                started = _iso_local(last.get('StartTimeUtc') or '')
                elapsed = 0
                try:
                    if started:
                        _sd = datetime.datetime.strptime(started[:19], "%Y-%m-%d %H:%M:%S")
                        elapsed = max(0, int((datetime.datetime.now() - _sd).total_seconds()))
                except Exception:
                    elapsed = 0
                running.append({
                    "kind": "emby", "id": str(t.get('Id') or ''), "name": str(t.get('Name') or '计划任务'),
                    "desc": str(t.get('Description') or '正在后台运行中'),
                    "pct": round(max(0.0, min(100.0, float(t.get('CurrentProgressPercentage') or 0))), 1),
                    "category": str(t.get('Category') or ''), "started": started, "elapsed": elapsed,
                })

        try:
            from app.routers import users as _ur
            with _ur._BATCH_JOBS_LOCK:
                bruns = [dict(j) for j in _ur._BATCH_JOBS.values() if j.get('state') == 'running']
            for j in bruns:
                total = int(j.get('total') or 0)
                done = int(j.get('done') or 0)
                elapsed = max(1.0, time.time() - float(j.get('started_at') or time.time()))
                rate = done / elapsed
                eta = int(round((total - done) / rate)) if rate > 0 and total > done else 0
                running.append({
                    "kind": "batch", "id": str(j.get("id") or ""), "name": j.get("title") or "批量任务",
                    "scope": j.get("scope") or "",
                    "desc": "正在逐个账号写入权限，请勿关闭页面",
                    "pct": round(done * 100.0 / total, 1) if total else 0,
                    "done": done, "total": total,
                    "ok": int(j.get("ok") or 0), "failed": int(j.get("failed") or 0),
                    "rate": round(rate, 1), "eta": eta,
                    "started": _fmt_epoch(j.get("started_at")), "elapsed": int(elapsed),
                })
        except Exception:
            pass

        rows = task_runs.recent(limit=16)
        failures = []
        seen_jobs = set()
        for row in rows:
            if str(row.get('status') or '') not in ('Failed', 'Aborted', 'Cancelled'):
                continue
            ex = row.get('extra_obj') or {}
            fis = ex.get('fail_items') if isinstance(ex, dict) else None
            if str(row.get('task_id') or '').startswith('batch:') and fis:
                if row.get('task_id') in seen_jobs:
                    continue
                seen_jobs.add(row.get('task_id'))
                for fi in fis:
                    failures.append({
                        "kind": "batch", "job_id": str(row.get('task_id') or '').replace('batch:', ''),
                        "task_id": row.get('task_id'), "short": str(fi.get('name') or fi.get('uid') or ''),
                        "name": str(row.get('name') or '批量任务'),
                        "reason": str(fi.get('reason') or '写入失败'),
                        "at": str(row.get('finished_at') or '')[11:16],
                        "payload": (ex.get('payload') or {}), "uid": str(fi.get('uid') or ''),
                    })
            elif str(row.get('task_id') or '').startswith('emby:'):
                emby_id = (ex.get('emby_id') if isinstance(ex, dict) else '') or str(row.get('task_id') or '')[5:]
                failures.append({
                    "kind": "emby", "emby_id": emby_id, "task_id": row.get('task_id'),
                    "short": str(row.get('name') or '计划任务'), "name": str(row.get('name') or '计划任务'),
                    "reason": str(row.get('detail') or '任务执行失败，请查看 Emby 日志'),
                    "at": str(row.get('finished_at') or '')[11:16],
                })
            if len(failures) >= 8:
                break

        recent = [{
            "task_id": r.get('task_id'), "name": r.get('name') or '',
            "status": r.get('status') or '', "status_label": task_runs.status_label(r.get('status')),
            "detail": str(r.get('detail') or '')[:60],
            "finished_at": r.get('finished_at') or '',
            "time": _fmt_rel_time(r.get('finished_at')),
        } for r in rows[:6]]

        return {"status": "success", "data": {
            "groups": groups, "running": running, "failures": failures[:8], "recent": recent,
            "updated_at": datetime.datetime.now().strftime("%H:%M"),
            "counts": {"running": len(running), "failed": len(failures)},
            "emby_error": emby_err,
        }}
    except Exception as e:
        return {"status": "error", "message": str(e)[:160]}


@router.post("/api/tasks/{task_id}/start")
async def start_task(task_id: str, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        media_api.post(f"/ScheduledTasks/Running/{task_id}", timeout=5)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@router.post("/api/tasks/{task_id}/stop")
async def stop_task(task_id: str, request: Request):
    if not request.session.get("user"): return {"status": "error"}
    try:
        media_api.delete(f"/ScheduledTasks/Running/{task_id}", timeout=5)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}