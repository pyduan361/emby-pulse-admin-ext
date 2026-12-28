"""任务执行流水（task_runs）。

任务中心「最近任务 / 失败明细」需要一个可查询的历史记录：
- Emby 计划任务：每次拉取 /ScheduledTasks 时，把各任务最近一次执行结果
  幂等写入（UNIQUE(task_id, finished_at)），历史会持续累积；
- 批量任务（批量续期 / 套用模板等）：`users._run_batch_job` 结束时写入一条，
  失败的用户明细放在 extra JSON 里，供 UI 展示与逐项重试。

时间统一存北京时间 'YYYY-MM-DD HH:MM:SS'，与库里其它表一致。
"""
import datetime
import json
import sqlite3

from app.core.config import DB_PATH

_READY = False
_STATUS_LABEL = {
    "Completed": "已完成",
    "Failed": "执行失败",
    "Cancelled": "已取消",
    "Aborted": "已中止",
    "ok": "已完成",
    "error": "执行失败",
}


def _now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_schema():
    global _READY
    if _READY:
        return
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            """CREATE TABLE IF NOT EXISTS task_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT DEFAULT '',
                name TEXT DEFAULT '',
                status TEXT DEFAULT '',
                started_at TEXT DEFAULT '',
                finished_at TEXT DEFAULT '',
                detail TEXT DEFAULT '',
                extra TEXT DEFAULT '',
                UNIQUE(task_id, finished_at)
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_task_runs_finished ON task_runs(finished_at)")
        conn.commit()
        conn.close()
        _READY = True
    except Exception:
        pass


def status_label(status):
    return _STATUS_LABEL.get(str(status or ""), str(status or "未知"))


def record(task_id, name, status, started_at="", finished_at="", detail="", extra=None):
    """写入一条执行记录；同一 task_id + finished_at 只保留一条（幂等）。"""
    ensure_schema()
    try:
        ex = ""
        if extra is not None:
            try:
                ex = json.dumps(extra, ensure_ascii=False)
            except Exception:
                ex = ""
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.execute(
            "INSERT OR IGNORE INTO task_runs(task_id, name, status, started_at, finished_at, detail, extra) "
            "VALUES (?,?,?,?,?,?,?)",
            (str(task_id or ""), str(name or ""), str(status or ""),
             str(started_at or ""), str(finished_at or _now_str()), str(detail or "")[:500], ex),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def recent(limit=8, status=None):
    ensure_schema()
    out = []
    try:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        if status:
            rows = conn.execute(
                "SELECT * FROM task_runs WHERE status = ? ORDER BY finished_at DESC, id DESC LIMIT ?",
                (str(status), int(limit)),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM task_runs ORDER BY finished_at DESC, id DESC LIMIT ?", (int(limit),)
            ).fetchall()
        for r in rows:
            d = dict(r)
            ex = {}
            try:
                ex = json.loads(d.get("extra") or "{}") or {}
            except Exception:
                ex = {}
            d["extra_obj"] = ex if isinstance(ex, dict) else {}
            out.append(d)
        conn.close()
    except Exception:
        pass
    return out


def last_batch():
    """最近一条批量任务记录（没有返回 None）。"""
    rows = recent(limit=30)
    for r in rows:
        if str(r.get("task_id") or "").startswith("batch:"):
            return r
    return None
